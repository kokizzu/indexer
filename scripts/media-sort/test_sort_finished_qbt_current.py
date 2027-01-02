#!/usr/bin/env python3
"""Regression checks for contextual season routing and scoped qB applies."""

import importlib.util
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time
import zlib
from contextlib import redirect_stdout
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).with_name("sort_finished_qbt_current.py")
SPEC = importlib.util.spec_from_file_location("sort_finished_qbt_current_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def test_review_hold_survives_isolated_plans_and_stale_apply() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        path = root / "qbt-holds.json"
        source = root / "[Judas] Example - S01E12.mkv"
        source.write_bytes(b"edition pending")
        digest = "a" * 40
        info = dict(hash=digest, name=source.name, content_path=str(source), progress=1, amount_left=0)
        path.write_text(json.dumps({digest: "verify cut"}))
        with patch.object(MODULE, "QBT_HOLDS", path, create=True), \
                patch.object(MODULE, "STATE_DIR", root / "selected"), \
                patch.object(MODULE, "rule_for", side_effect=AssertionError("routed held item")), \
                patch.object(MODULE.time, "sleep"):
            rows = MODULE.build_plan(object(), [info], {digest: [source]}, {digest: source},
                                     library_index_ready=True, plan_hashes=digest)
            assert len(rows) == 1 and rows[0]["status"] == "review"
            assert "verify cut" in rows[0]["reason"] and rows[0]["delete_files"] == "false"
            stale = dict(rows[0], status="apply", action="delete_qbt_duplicate", delete_files="true")
            result = MODULE.apply_rows(object(), [stale])[0]
            assert result["result"] == "error" and "verify cut" in result["detail"]
            assert source.read_bytes() == b"edition pending"
            path.write_text('{"partial": "bad hash"}')
            assert MODULE.apply_rows(object(), [stale])[0]["result"] == "error"


def test_sorter_index_receipt_queue_retries_idempotently() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "staging" / "Example S01E01.mkv"
        destination = root / "library" / "Example S01E01.mkv"
        row = {
            "hash": "a" * 40,
            "action": "move_remove_qbt",
            "source": str(source),
            "destination": str(destination),
            "batch_members": "[]",
            "merge_plan": "",
            "cleanup_extras": "[]",
        }
        success = dict(row, result="moved_and_qbt_removed", detail="verified")
        operations = MODULE.index_receipt_operations(success)
        assert operations == [{
            "kind": "move",
            "source": str(source),
            "destination": str(destination),
            "destination_scope": str(destination.parent),
        }], operations
        assert MODULE.index_receipt_operations(dict(row, result="error")) == []
        deleted = MODULE.index_receipt_operations(dict(row, result="deleted_qbt_and_file"))
        assert deleted == [{"kind": "delete", "source": str(source)}], deleted
        extra = root / "staging" / "sample.nfo"
        batch_source = root / "staging" / "Example S01E02.mkv"
        batch_destination = root / "library" / "Example S01E02.mkv"
        batch = dict(
            row,
            result="moved_and_qbt_removed",
            batch_members=json.dumps([{"name": batch_source.name, "source": str(batch_source)}]),
            member_receipts=json.dumps([{
                "name": batch_source.name,
                "source": str(batch_source),
                "destination": str(batch_destination),
            }]),
            removed_extras=json.dumps([{"path": str(extra), "size": 10, "sha256": ""}]),
        )
        assert MODULE.index_receipt_operations(batch) == [
            {
                "kind": "move",
                "source": str(batch_source),
                "destination": str(batch_destination),
                "destination_scope": str(batch_destination.parent),
            },
            {"kind": "delete", "source": str(extra)},
        ]

        mixed_source = root / "staging" / "Example S01E03.mkv"
        loser_source = root / "staging" / "Example S01E04.mkv"
        old_existing = root / "alias" / "Example S01E05.mkv"
        final_existing = root / "library" / "Example S01E05.mkv"
        mixed = dict(
            row,
            result="merged_qbt_batch_and_qbt_removed",
            batch_members=json.dumps([
                {"name": mixed_source.name, "source": str(mixed_source)},
                {"name": loser_source.name, "source": str(loser_source)},
            ]),
            batch_keeper_plan=json.dumps([
                {"name": mixed_source.name, "origin": "qbt"},
                {"name": final_existing.name, "origin": "existing", "path": str(old_existing)},
            ]),
            member_receipts=json.dumps([
                {"name": mixed_source.name, "origin": "qbt", "path": str(root / "library" / mixed_source.name)},
                {"name": final_existing.name, "origin": "existing", "path": str(final_existing)},
            ]),
            removed_extras="[]",
        )
        assert MODULE.index_receipt_operations(mixed) == [
            {
                "kind": "move",
                "source": str(mixed_source),
                "destination": str(root / "library" / mixed_source.name),
                "destination_scope": str(root / "library"),
            },
            {"kind": "delete", "source": str(loser_source)},
            {
                "kind": "move",
                "source": str(old_existing),
                "destination": str(final_existing),
                "destination_scope": str(final_existing.parent),
            },
        ]

        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            @staticmethod
            def read() -> bytes:
                return b'{"accepted":true}'

        def fake_urlopen(request, timeout):
            requests.append((request, timeout))
            if len(requests) == 1:
                raise MODULE.URLError("temporary receipt service failure")
            return Response()

        original_urlopen = MODULE.urlopen
        try:
            MODULE.urlopen = fake_urlopen
            with patch.object(MODULE, "STATE_DIR", root / "state"), \
                    patch.dict(os.environ, MEDIA_OPS_URL="http://indexer.test"):
                first = MODULE.sync_index_receipts([success])
                ledger_path = MODULE.index_receipt_state_path()
                ledger = MODULE.read_rows(ledger_path)
                assert first["pending"] == 1 and first["accepted"] == 0, first
                assert len(ledger) == 1 and ledger[0]["state"] == "pending", ledger
                receipt_id = ledger[0]["id"]
                request = requests[0][0]
                assert request.full_url == "http://indexer.test/api/media-ops/record-external-move"
                assert json.loads(request.data) == {
                    "sourcePath": str(source),
                    "destinationPath": str(destination),
                    "destinationScope": str(destination.parent),
                }

                second = MODULE.sync_index_receipts([success])
                assert second["pending"] == 0 and second["accepted"] == 1, second
                ledger = MODULE.read_rows(ledger_path)
                assert len(ledger) == 1 and ledger[0]["id"] == receipt_id
                assert ledger[0]["state"] == "accepted" and ledger[0]["attempts"] == "2", ledger
                third = MODULE.sync_index_receipts([success])
                assert third["pending"] == 0 and third["accepted"] == 1, third
                assert len(requests) == 2, len(requests)
                with patch.object(MODULE, "RESULTS", root / "state" / "results.tsv"), \
                        patch.object(
                            MODULE, "QbtClient", side_effect=AssertionError("receipt retry must not contact qB"),
                        ), redirect_stdout(io.StringIO()):
                    MODULE.write_rows(MODULE.RESULTS, [success])
                    assert MODULE.main([str(SCRIPT), "sync-index-receipts"]) == 0
        finally:
            MODULE.urlopen = original_urlopen


def test_inspect_index_receipts_reports_pending_receipt_details() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "staging" / "Example S01E01.mkv"
        destination = root / "library" / "Example S01E01.mkv"
        ledger = [
            {
                "id": "move-pending",
                "kind": "move",
                "source": str(source),
                "destination": str(destination),
                "destination_scope": str(destination.parent),
                "endpoint": "/api/media-ops/record-external-move",
                "state": "pending",
                "attempts": "3",
                "last_error": "HTTPError: HTTP Error 404: Not Found",
            },
            {
                "id": "delete-accepted",
                "kind": "delete",
                "source": str(root / "staging" / "Already removed.mkv"),
                "destination": "",
                "destination_scope": "",
                "endpoint": "/api/media-ops/record-external-delete",
                "state": "accepted",
                "attempts": "1",
                "last_error": "",
            },
            {
                "id": "move-superseded",
                "kind": "move",
                "source": str(root / "Downloads" / "Already imported.mkv"),
                "destination": str(root / "library" / "Already imported.mkv"),
                "destination_scope": str(root / "library"),
                "endpoint": "/api/media-ops/record-external-move",
                "state": "superseded",
                "attempts": "4",
                "last_error": "HTTPError: HTTP Error 400: source outside configured index roots",
                "resolution": "destination already present in ClickHouse",
            },
        ]
        with patch.object(MODULE, "STATE_DIR", root / "state"):
            MODULE.write_rows(MODULE.index_receipt_state_path(), ledger)
            captured = io.StringIO()
            with redirect_stdout(captured):
                assert MODULE.main([str(SCRIPT), "inspect-index-receipts"]) == 0

        report = json.loads(captured.getvalue())
        assert report["accepted"] == 1 and report["pending"] == 1, report
        assert report["superseded"] == 1, report
        assert report["receipts"] == [ledger[0]], report
        assert report["superseded_receipts"] == [ledger[2]], report


def test_supersede_index_receipt_is_exact_idempotent_and_never_retried() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        pending = {
            "id": "move-exact",
            "kind": "move",
            "source": str(root / "Downloads" / "Imported.mkv"),
            "destination": str(root / "library" / "Imported.mkv"),
            "destination_scope": str(root / "library"),
            "endpoint": "/api/media-ops/record-external-move",
            "state": "pending",
            "attempts": "16",
            "last_error": "HTTPError: HTTP Error 400: source outside configured index roots",
        }
        reason = "verified destination is already indexed; source is outside configured roots"
        with patch.object(MODULE, "STATE_DIR", root / "state"):
            MODULE.write_rows(MODULE.index_receipt_state_path(), [pending])
            first = MODULE.supersede_index_receipt("move-exact", reason)
            second = MODULE.supersede_index_receipt("move-exact", reason)
            assert first == second, (first, second)
            assert first["state"] == "superseded" and first["resolution"] == reason, first
            with patch.object(
                MODULE, "urlopen", side_effect=AssertionError("superseded receipt must not be retried"),
            ):
                summary = MODULE.sync_index_receipts([])
            assert summary == {"queued": 0, "accepted": 0, "pending": 0, "superseded": 1}, summary
            try:
                MODULE.supersede_index_receipt("move-other", reason)
            except ValueError as exc:
                assert "not found" in str(exc), exc
            else:
                raise AssertionError("unknown receipt ID was superseded")


def test_pinned_file_check_accepts_resolved_mount_alias() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        keeper = root / "keeper.mkv"
        alias = root / "mount-alias" / "keeper.mkv"
        alias.parent.mkdir()
        keeper.write_bytes(b"verified keeper")
        alias.symlink_to(keeper)

        class Pins:
            @staticmethod
            def resolve(path):
                return Path(path).resolve(strict=True)

        MODULE.verify_pinned_file(Pins(), alias, len(b"verified keeper"))
        impostor = root / "impostor.mkv"
        impostor.write_bytes(b"verified keeper")
        class WrongPins:
            @staticmethod
            def resolve(_path):
                return impostor

        try:
            MODULE.verify_pinned_file(WrongPins(), alias, len(b"verified keeper"))
        except ValueError as exc:
            assert "does not resolve to the pinned file" in str(exc)
        else:
            raise AssertionError("same-size but different file passed pinned identity verification")


def test_nested_subtitle_after_partial_merge() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        primary = root / "Francesca S01 2014 [-4,6of12Ew0]=raw"
        sibling = root / "Francesca S01 2014 [-2,6of12Ew0]=raw"
        target = root / "Francesca S01 2014 [6of12Ew0]=raw"
        primary.mkdir()
        video = primary / "Francesca - 06 [720p].mp4"
        video.touch()
        wrapper = sibling / (video.stem + "[ARR]")
        wrapper.mkdir(parents=True)
        subtitle = wrapper / (video.stem + ".[ARR].ass")
        subtitle.write_bytes(b"sub")
        (wrapper / "Francesca - 07 [720p].[ARR].ass").touch()
        rule = MODULE.Rule("francesca", "anime_episode", root, "Francesca", ("Francesca",), 1, 12)
        items, conflicts, _, _, _ = MODULE.build_merge_plan([sibling], target, [], rule, primary)
        assert not conflicts and items == [f"move=>{subtitle}=>{target / subtitle.name}"]
        video.with_suffix(".mkv").touch()
        assert not MODULE.build_merge_plan([sibling], target, [], rule, primary)[0]


def test_mixed_editions_are_not_merge_losers() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        regular = root / "Senran Kagura S01 [12Ew0]"
        alternate = root / "Senran Kagura, Ninja Flash S01 2013 [12Ew0]=unc=check"
        regular.mkdir()
        alternate.mkdir()
        episode = regular / "Senran Kagura S01E01.mkv"
        episode.write_bytes(b"small")
        other = alternate / "Senran Kagura S01E01 1080p.mkv"
        other.write_bytes(b"different cut")
        rule = MODULE.Rule("senran", "anime_episode", root, "Senran Kagura", ("Senran Kagura",), 1, 1)
        for source, target in ((regular, alternate), (alternate, regular)):
            items, conflicts, count, size, losers = MODULE.build_merge_plan(
                [source], target, [], rule, target)
            assert conflicts and conflicts[0].startswith("edition-conflict:E01"), (items, conflicts, losers)
            assert (items, count, size, losers) == ([], 0, 0, [])
        assert MODULE.release_edition_status(regular.name + "=unc") == "uncensored"
        assert MODULE.release_edition_status(regular.name + "=unclear") == "unknown"
        assert MODULE.release_edition_status(regular.name + "=cen") == "censored"
        assert MODULE.choose_episode_keeper("Other", 5, [other], episode.name) == ("existing", other, [])
        assert MODULE.choose_episode_keeper("Other", other.stat().st_size, [episode], other.name,
                                            source_path=other) == ("source", None, [])


def test_previous_as_batch_results_through_full_planner() -> None:
    cases = (
        (
            "[Judas] Paripi Koumei (Ya Boy Kongming!) (Season 01) [BD 1080p][HEVC x265 10bit]",
            "Paripi Koumei (Ya Boy Kongming!) (Season 01) [BD S01 [12Ew0]",
            "Paripi Koumei, Ya Boy Kongming! S01 [12Ew0]",
            12,
        ),
        (
            "[Judas] Yuusha ga Shinda! (The Legendary Hero Is Dead!) (Season 01) [1080p][HEVC x265]",
            "Yuusha ga Shinda! (The Legendary Hero Is Dead!) [1080p][HEVC S01 [12Ew0]",
            "Yuusha ga Shinda!, The Legendary Hero Is Dead! S01 [12Ew0]",
            12,
        ),
        (
            "[Judas] Yoku Wakaru Gendai Mahou (Modern Magic Made Simple) (Season 01) [BD 1080p][HEVC x265]",
            "Yoku Wakaru Gendai Mahou (Modern Magic Made Simple) (Season 01) [BD S01 [12Ew0]",
            "Yoku Wakaru Gendai Mahou, Modern Magic Made Simple S01 [12Ew0]",
            12,
        ),
        (
            "[Judas] Kinsou no Vermeil Gakeppuchi Majutsushi wa Saikyou no Yakusai to Mahou Sekai o Tsukisusumu "
            "(Vermeil in Gold) (Season 01) [1080p][HEVC x265 10bit]",
            "Kinsou no Vermeil Gakeppachi Majutsushi wa Saikyou no Yakusai to Mahou Sekai o Tsukisusumu "
            "(Vermeil in Gold) (Season 01) [1080p][HEVC S01 [12Ew0]",
            "Kinsou no Vermeil, Vermeil in Gold S01 [12Ew0]",
            12,
        ),
    )

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final = base / "_as"
        anime_staging = base / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        infos: list[dict[str, object]] = []
        source_by_hash: dict[str, Path] = {}
        manifests: dict[str, list[dict[str, object]]] = {}

        for index, (release_name, previous_bad_name, _expected, episode_count) in enumerate(cases, 1):
            torrent_hash = f"{index:040x}"
            content = anime_staging / f"release-{index}"
            content.mkdir()
            previous_bad = anime_final / previous_bad_name
            previous_bad.mkdir()
            entries = []
            for episode in range(1, episode_count + 1):
                filename = f"Series.S01E{episode:02d}.mkv"
                source = content / filename
                source.write_bytes(bytes([episode]) * 32)
                entries.append({
                    "name": filename,
                    "size": source.stat().st_size,
                    "priority": 1,
                })
                if episode == 1:
                    source_by_hash[torrent_hash] = source
            infos.append({
                "hash": torrent_hash,
                "name": release_name,
                "progress": 1,
                "amount_left": 0,
                "save_path": str(anime_staging),
                "content_path": str(content),
                "size": sum(int(entry["size"]) for entry in entries),
            })
            manifests[torrent_hash] = entries

        class PreviousAsResultsQbt:
            @staticmethod
            def files(torrent_hash: str) -> list[dict[str, object]]:
                return manifests[torrent_hash]

        try:
            rows = MODULE.build_plan(
                PreviousAsResultsQbt(),
                infos_override=infos,
                managed_paths_by_hash_override={},
                source_by_hash_override=source_by_hash,
                library_index_ready=True,
            )
            assert len(rows) == len(cases), rows
            expected_by_release = {
                release: expected for release, _old, expected, _count in cases
            }
            for row in rows:
                expected = expected_by_release[row["qbt_name"]]
                assert row["status"] == "apply", row
                assert Path(row["destination_dir"]).name == expected, row
                assert "1080p" not in row["destination_dir"], row
                assert "HEVC" not in row["destination_dir"], row
                previous_bad = next(
                    old for release, old, _target, _count in cases
                    if release == row["qbt_name"]
                )
                assert str(anime_final / previous_bad) in row["merge_sources"], row
            replay_planner_mix(infos, manifests, source_by_hash, rows)
            # Absolute release numbers are not a completed first-season count.
            digest = "a" * 40
            name = "[SubsPlease] Kusuriya no Hitorigoto (49-60) (480p)"
            content = anime_staging / name
            content.mkdir()
            entries = []
            for number in range(49, 61):
                version = "v3" if number == 49 else ""
                filename = f"[SubsPlease] Kusuriya no Hitorigoto - {number}{version} (480p) [9184513E].mkv"
                (content / filename).write_bytes(bytes([number]) * 32)
                entries.append(dict(name=filename, size=32, priority=1))
            manifests[digest] = entries
            info = dict(hash=digest, name=name, progress=1, amount_left=0, size=384,
                        save_path=str(anime_staging), content_path=str(content))
            client = PreviousAsResultsQbt()
            source = content / entries[0]["name"]
            plan = MODULE.build_plan(client, infos_override=[info], managed_paths_by_hash_override={},
                                     source_by_hash_override={digest: source}, library_index_ready=True)
            target = anime_staging / "Kusuriya no Hitorigoto, The Apothecary Diaries S03 2026 [12of_w0]"
            assert plan[0]["status"] == "apply" and plan[0]["destination_dir"] == str(target), plan
            entries[-1]["name"] = "[SubsPlease] Kusuriya no Hitorigoto - 48 (480p).mkv"
            assert MODULE.rule_for(client, info, source) is None
        finally:
            MODULE.reset_library_index()
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging


def test_title_named_batch_is_not_its_own_keeper() -> None:
    with tempfile.TemporaryDirectory() as temp, patch.object(
        MODULE, "ANIME_STAGING", Path(temp) / "_as-new"
    ), patch.object(MODULE, "ANIME_FINAL", Path(temp) / "_as"):
        MODULE.ANIME_FINAL.mkdir()
        title = "Kyoto Teramachi Sanjou no Holmes"
        content = MODULE.ANIME_STAGING / title
        content.mkdir(parents=True)
        names = [f"[zza] {title} - {n:02d} [1080p.x265].mkv" for n in range(1, 13)]
        entries = []
        for name in [*names, "folder.jpg"]:
            (content / name).write_bytes(b"test")
            entries.append({"name": f"{title}/{name}", "size": 4, "priority": 1, "progress": 1})
        digest = "a" * 40
        info = {"hash": digest, "name": f"[zza] {title} [1080p.x265][multisubs:eng,ara]",
                "save_path": str(content.parent), "content_path": str(content),
                "size": 52, "progress": 1, "amount_left": 0}

        class Client:
            def files(self, _digest):
                return entries

        row, = MODULE.build_plan(Client(), infos_override=[info], managed_paths_by_hash_override={},
                                 source_by_hash_override={digest: content / names[0]}, library_index_ready=True)
        assert row["action"] == "move_remove_qbt", (row["action"], row["reason"])
        assert Path(row["destination_dir"]) == MODULE.ANIME_FINAL / (
            "Holmes of Kyoto, Kyoto Teramachi Sanjou no Holmes S01 [12Ew0]"
        ), row["destination_dir"]
        assert not row["rename_from"] and not row["merge_sources"]
        assert {Path(m["flat_destination"]).name for m in json.loads(row["batch_members"])} == {
            *names, "folder.jpg",
        }
        members = json.loads(row["batch_members"])[:-1]
        stale = dict(row, batch_members=json.dumps(members), batch_keeper_plan=json.dumps([
            {"path": m["source"], "size": m["size"], "episode": m["episode"]} for m in members
        ]))
        try:
            MODULE.apply_qbt_batch_duplicate(Client(), stale, info)
        except ValueError as exc:
            assert "own keeper" in str(exc), exc
        else:
            raise AssertionError("accepted stale self-deletion plan")


def test_batch_owner_paths_resolved_once_per_preview() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        library = root / "Example"
        library.mkdir()
        other = root / "other"
        other.mkdir()
        alias = root / "alias"
        alias.symlink_to(other)
        rule = MODULE.Rule("example", "anime_episode", root, "Example", ("Example",), 1, 1)
        files = [library / f"Example.S01E{i:02}.mkv" for i in range(1, 13)]
        for path in files:
            path.write_bytes(b"test")
        manifest = [{"name": p.name, "size": 20} for p in files]
        calls = []
        original = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == alias:
                calls.append(path)
            return original(path, *args, **kwargs)

        def preview(owner):
            return MODULE.plan_qbt_batch_duplicate_keepers(manifest, rule, [library], [owner])

        with patch.object(Path, "resolve", resolve), patch.object(
            MODULE, "choose_episode_keeper", side_effect=lambda g, s, paths, *a, **kw: ("existing", paths[0], [])
        ):
            assert len(preview(alias)[0]) == 12
            assert len(calls) == 1, len(calls)
            alias.unlink()
            alias.symlink_to(library)
            assert preview(alias) is None
            assert preview(files[-1]) is None
            assert preview(files[-1] / "child") is None


def test_batch_preview_hash_is_never_a_playback_receipt() -> None:
    gate = sys.modules["media_integrity_gate"]
    with tempfile.TemporaryDirectory() as temp, patch.object(gate, "ROOT", Path(temp)):
        root = Path(temp)
        path = root / "Episode.mkv"
        path.write_bytes(b"original")
        with sqlite3.connect(root / "receipts.sqlite") as db:
            gate.ensure_receipt_schema(db)
        with patch.object(MODULE, "sha256_file", wraps=MODULE.sha256_file) as read:
            first = MODULE.planned_keeper_digest(path)
            assert MODULE.planned_keeper_digest(path) == first
            assert read.call_count == 1, read.call_count
            assert gate.cached_digest_for_identity(path, path.stat()) is None
            frozen = MODULE.cleanup_snapshot([path], preview=True)
            assert read.call_count == 1
            MODULE.verify_cleanup_entries(frozen, [])
            assert read.call_count == 2
            replacement = root / "replacement"
            replacement.write_bytes(b"replaced")
            replacement.replace(path)
            assert MODULE.planned_keeper_digest(path) != first
            assert read.call_count == 3
            try:
                MODULE.verify_cleanup_entries(frozen, [])
            except ValueError as exc:
                assert "hash changed" in str(exc)
            else:
                raise AssertionError("stale cleanup accepted")


def test_batch_keeper_digest_reuses_exact_receipt_only() -> None:
    gate = sys.modules["media_integrity_gate"]
    with tempfile.TemporaryDirectory() as temp, patch.object(gate, "ROOT", Path(temp)):
        root = Path(temp)
        keeper = root / "[SubsPlease] Example - 01.mkv"
        keeper.write_bytes(b"original")
        digest = MODULE.sha256_file(keeper)
        with sqlite3.connect(root / "receipts.sqlite") as db:
            gate.ensure_receipt_schema(db)
            gate.remember_file_identity(db, keeper, keeper.stat(), digest)
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (digest, 8, json.dumps({
                "sha256": digest, "size": 8, "decode_exit": 0,
                "probe": {"streams": [{"codec_type": "video"}]},
            })))
        rule = MODULE.Rule("example", "anime_episode", root, "Example", ("Example",), 1, 1)
        manifest = [{"name": "Example.S01E01.mkv", "size": 20, "destination": str(root / "new.mkv")}]
        with patch.object(MODULE, "choose_episode_keeper", return_value=("existing", keeper, [])), \
                patch.object(MODULE, "sha256_file", wraps=MODULE.sha256_file) as read:
            def plan():
                return MODULE.plan_qbt_batch_keepers(manifest, rule, [root], [], root)[0][0]["sha256"]

            assert plan() == digest
            read.assert_not_called()
            replacement = root / "replacement"
            replacement.write_bytes(b"replaced")
            replacement.replace(keeper)
            assert plan() == hashlib.sha256(b"replaced").hexdigest()
            read.assert_called_once_with(keeper)


def test_romelia_first_cour_batches_share_staging_target() -> None:
    with tempfile.TemporaryDirectory() as temp, patch.object(
        MODULE, "ANIME_STAGING", Path(temp) / "_as-new"
    ), patch.object(MODULE, "ANIME_FINAL", Path(temp) / "_as"):
        MODULE.ANIME_STAGING.mkdir()
        MODULE.ANIME_FINAL.mkdir()
        for release, pattern in (
            ("[Judas] Romelia Senki (Romelia War Chronicle) (Season 01) [1080p]",
             "[Judas] Romelia War - S01E{:02d}.mkv"),
            ("[SubsPlease] Romelia Senki (01-12) (480p) [Batch]",
             "[SubsPlease] Romelia Senki - {:02d} (480p).mkv"),
        ):
            entries = [{"name": pattern.format(n), "size": 32} for n in range(1, 13)]
            client = Mock()
            client.files.return_value = entries
            source = MODULE.ANIME_STAGING / entries[0]["name"]
            rule = MODULE.rule_for(client, {"name": release, "hash": "a" * 40}, source)
            assert rule.total == 24, rule
            target = MODULE.destination_for(rule, source, additional_episodes=set(range(1, 13)))[0]
            assert target == MODULE.ANIME_STAGING / (
                "Romelia War Chronicle, Romelia Senki S01 2026 [12of24Ew0]"
            ), target


def test_kanata_batch_stays_in_existing_incomplete_season() -> None:
    assert MODULE.global_anime_season_total("Kanata kara S01E12", 1) == 24
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final = base / "_as"
        anime_staging = base / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        existing = anime_staging / "Kanata kara, From Far Away S01 2026 [12of_w0]=check"
        existing.mkdir()
        for episode in range(1, 13):
            (existing / f"[Judas] Kanata kara - {episode:02d} [1080p HEVC].mkv").write_bytes(b"keeper")
        content = anime_staging / "kanata-batch"
        content.mkdir()
        digest = "b" * 40
        entries = []
        for episode in range(1, 13):
            name = f"[Judas] Kanata kara - S01E{episode:02d}.mkv"
            source = content / name
            source.write_bytes(b"batch")
            entries.append({"name": name, "size": source.stat().st_size, "priority": 1})
        info = {
            "hash": digest,
            "name": "[Judas] Kanata kara (From Far Away) (Season 01) [1080p][HEVC x265]",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(anime_staging),
            "content_path": str(content),
            "size": sum(int(entry["size"]) for entry in entries),
        }

        class KanataQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        try:
            routed = MODULE.rule_for(KanataQbt(), info, content / str(entries[0]["name"]))
            assert routed and routed.display == "From Far Away, Kanata kara", routed
            assert routed.key == "kanata_kara_s01", routed
            assert routed.root == anime_staging and routed.total == 24, routed
            with patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                    patch.object(MODULE, "verify_media_integrity", MODULE.sha256_file), \
                    patch.object(MODULE, "english_subtitle_status", return_value=True):
                rows = MODULE.build_plan(
                    KanataQbt(),
                    infos_override=[info],
                    managed_paths_by_hash_override={},
                    source_by_hash_override={digest: content / str(entries[0]["name"])},
                    library_index_ready=True,
                )
            assert len(rows) == 1, rows
            row = rows[0]
            target = Path(row["destination_dir"])
            assert row["status"] == "apply", row
            assert target.parent == anime_staging, row
            assert target.name == "From Far Away, Kanata kara S01 2026 [12of24Ew0]=check", row
            assert str(existing) in row["merge_sources"].split(";"), row
            with patch.object(MODULE, "global_anime_episode", return_value=None):
                batch_rule = MODULE.rule_for(KanataQbt(), info, content / str(entries[0]["name"]))
            assert batch_rule and batch_rule.kind == "anime_batch", batch_rule
            assert batch_rule.root == anime_staging and batch_rule.total == 24, batch_rule
            assert batch_rule.episodes == tuple(range(1, 13)), batch_rule
            batch_target = MODULE.destination_for(
                batch_rule, content / str(entries[0]["name"]),
            )[0]
            assert batch_target == target, batch_target
        finally:
            MODULE.reset_library_index()
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging


def test_flat_recovery_does_not_promote_a_single_batch_member():
    with tempfile.TemporaryDirectory() as root:
        final, staging = Path(root) / "_as", Path(root) / "_as-new"
        title = "I-Chu - Halfway Through the Idol"
        folder = staging / f"{title} [-8,10-12of_w0]"
        folder.mkdir(parents=True)
        entries = [dict(name=f"[SubsPlease] {title} - {ep:02} (1080p) [B2188FC2].mkv",
                        priority=int(ep == 9), progress=int(ep == 9), size=7) for ep in range(1, 13)]
        source = folder / entries[8]["name"]
        source.write_bytes(b"episode")
        info = dict(name=f"[SubsPlease] {title} (01-12) (1080p) [Batch]",
                    hash="b"*40, progress=1, amount_left=0, size=7,
                    content_path=str(folder), save_path=str(folder))

        class Client:
            def files(self, digest):
                return entries

        with patch.object(MODULE, "ANIME_FINAL", final), patch.object(MODULE, "ANIME_STAGING", staging), \
                patch.object(MODULE, "manual_alias_rows", return_value=[]):
            row, = MODULE.build_plan(Client(), infos_override=[info], managed_paths_by_hash_override={},
                                     source_by_hash_override={info["hash"]: source}, library_index_ready=True)
            assert row["status"] != "apply" and "detach-plan" in row["reason"], row


def test_wonder_egg_special_is_not_an_extra_regular_episode():
    with tempfile.TemporaryDirectory() as root:
        final, staging = Path(root) / "_as", Path(root) / "_as-new"
        name = "Wonder Egg Priority Special 2021 [1Ew0]"
        regular = final / "Wonder Egg Priority S01 2021 [12Ew0]"
        regular.mkdir(parents=True)
        for ep in range(1, 13):
            (regular / f"[Judas] Wonder Egg Priority - S01E{ep:02}.mkv").write_bytes(b"regular")
        source = staging / name / "[Judas] Wonder Egg Priority - S01E13.mkv"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"special")
        info = dict(name="[Judas] Wonder Egg Priority - S01E13 (Special) [1080p][HEVC x265 10bit][Eng-Subs]",
                    hash="a"*40, progress=1, amount_left=0, size=7,
                    content_path=str(source), save_path=str(source.parent))

        class Client:
            def files(self, digest):
                return [dict(name=source.name, size=7, priority=1, progress=1)]

        with patch.object(MODULE, "ANIME_FINAL", final), patch.object(MODULE, "ANIME_STAGING", staging), \
                patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                patch.object(MODULE, "verify_media_integrity", MODULE.sha256_file), \
                patch.object(MODULE, "english_subtitle_status", return_value=True):
            def plan():
                row, = MODULE.build_plan(Client(), infos_override=[info], managed_paths_by_hash_override={},
                                         source_by_hash_override={info["hash"]: source}, library_index_ready=True)
                return row

            row = plan()
            assert row["status"] == "apply" and row["action"] == "move_remove_qbt", row
            assert row["destination"] == str(final / name / source.name), row
            assert not row["rename_from"] and not row.get("cleanup_path"), row
            (final / "Wonder Egg Priority Special [1EwX]").mkdir()
            assert plan()["status"] != "apply"


def test_black_clover_s02_finale_stays_in_existing_final_season() -> None:
    assert MODULE.global_anime_season_total("Black Clover S02E13", 2) == 13
    episode = MODULE.global_anime_episode("[SubsPlease] Black Clover - 183 (480p).mkv")
    assert episode and episode[2:] == (2, 13, 13), episode
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final = base / "_as"
        anime_staging = base / "_as-new"
        content = base / "download"
        anime_final.mkdir()
        anime_staging.mkdir()
        content.mkdir()
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        existing = anime_final / "Black Clover S02 2026 [12Ew0]=check"
        existing.mkdir()
        for absolute in range(171, 183):
            (existing / f"[SubsPlease] Black Clover - {absolute} (480p).mkv").write_bytes(b"keeper")
        name = "[SubsPlease] Black Clover - 183 (480p) [A87443EA].mkv"
        source = content / name
        source.write_bytes(b"episode 183")
        entry = {"name": name, "size": source.stat().st_size, "priority": 1}
        info = {
            "hash": "black-clover-s02-finale",
            "name": name,
            "progress": 1,
            "amount_left": 0,
            "save_path": str(content),
            "content_path": str(source),
            "size": source.stat().st_size,
        }

        class BlackCloverQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [entry]

        try:
            client = BlackCloverQbt()
            rule = MODULE.rule_for(client, info, source)
            assert rule and (rule.root, rule.season, rule.episode, rule.total) == (
                anime_staging, 2, 13, 13,
            ), rule
            with patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                    patch.object(MODULE, "verify_media_integrity", MODULE.sha256_file), \
                    patch.object(MODULE, "english_subtitle_status", return_value=True):
                rows = MODULE.build_plan(
                    client,
                    infos_override=[info],
                    managed_paths_by_hash_override={},
                    source_by_hash_override={info["hash"]: source},
                    library_index_ready=True,
                )
            assert len(rows) == 1, rows
            row = rows[0]
            target = Path(row["destination_dir"])
            assert row["status"] == "apply", row
            assert row["action"] == "move_remove_qbt", row
            assert target.parent == anime_final, row
            assert target.name == "Black Clover S02 2026 [13Ew0]=check", row
            assert str(existing) in row["merge_sources"].split(";"), row
        finally:
            MODULE.reset_library_index()
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging


def replay_planner_mix(batches, manifests, sources, expected):
    """Reproduce the 354 reserved / 2 unresolved / 4 routed workload without a live client."""
    infos = list(batches)
    for n in range(4, 360):
        name = f"Reserved Item {n}" if n >= 6 else f"Unresolved {n}"
        infos.append(dict(hash=f"{n+1:040x}", name=name, progress=1, amount_left=0,
                          category="Hnime" if n >= 6 else "", size=1))

    client = object.__new__(MODULE.QbtClient)
    client._files_cache = {}

    def manifest(endpoint, values):
        assert endpoint == "/api/v2/torrents/files"
        key = values["hash"]
        assert int(key, 16) <= 6, "reserved manifest requested"
        return manifests.get(key, [])

    client.json = manifest
    root = MODULE.ANIME_FINAL
    entries = [dict(path=str(p), dir=str(p.parent), base=p.name, root=str(root), is_dir=1,
                    modifiedAt=p.stat().st_mtime_ns // 1_000_000) for p in [root, *root.iterdir()]]
    for batch in batches:
        folder = Path(batch["content_path"])
        entries.append(dict(path=str(folder), dir=str(folder.parent), base=folder.name, root=str(folder.parent),
                            is_dir=1, modifiedAt=folder.stat().st_mtime_ns // 1_000_000))
    for n in range(1000):
        name = f"Unrelated Show {n} S01 [12Ew0]"
        entries.append(dict(path=str(root / name), dir=str(root), base=name, root=str(root), is_dir=1))
    responses = []

    def snapshot(request, timeout):
        hints = json.loads(request.data)["titleHints"]
        assert hints and not any("reserved" in hint for hint in hints)
        matches = [e for e in entries if e["path"] == str(root)
                   or any(h in MODULE.norm(e["base"]) for h in hints)] if scoped else entries
        responses.append(len(matches))
        body = {"entries": matches}
        if scoped:
            body["titleScoped"] = True
        return io.BytesIO(json.dumps(body).encode())

    def decisions(rows):
        assert len(rows) == len({row["hash"] for row in rows}) == 360
        assert sum(row["status"] == "apply" for row in rows) == 4
        assert sum("reserved" in row["reason"] for row in rows) == 354
        return {row["hash"]: row for row in rows}

    def source(client, info):
        assert info.get("category") != "Hnime"
        return sources.get(info["hash"])

    timings = {False: [], True: []}
    baseline = None
    with patch.object(MODULE, "source_for", source), patch.object(MODULE, "write_rows") as save, \
            patch.dict(os.environ, MEDIA_OPS_URL="http://fixture.invalid"), \
            patch.object(MODULE, "urlopen", snapshot), redirect_stdout(io.StringIO()):
        for scoped in (False, True, True, False, False, True):
            responses.clear()
            start = time.perf_counter()
            rows = MODULE.build_plan_stream(client, infos) if scoped else MODULE.build_plan(client, infos)
            timings[scoped].append(time.perf_counter() - start)
            assert 4 <= client._files_calls <= 6
            assert responses == ([9] if scoped else [1009]), responses
            assert all(MODULE.indexed_entry(Path(info["content_path"])) for info in batches)
            if scoped:
                assert save.call_args.args[1] == rows
            result = decisions(rows)
            if baseline is None:
                baseline = result
            assert result == baseline
    for row in expected:
        assert baseline[row["hash"]]["destination_dir"] == row["destination_dir"]
    print(f"PLANNER_REPLAY items=360 repeats=3 batch_median_s={statistics.median(timings[False]):.4f} "
          f"stream_median_s={statistics.median(timings[True]):.4f} identical=360")


def test_qbt_write_requires_pinned_destination():
    check_pinned_destination("/api/v2/torrents/add", "savepath")
    check_pinned_destination("/api/v2/torrents/setLocation", "location")


def test_payload_delete_requires_live_mount_and_stable_path():
    client = MODULE.QbtClient()
    digest = "b" * 40
    row = dict(save_path="/media/fixture/alias", content_path="/media/fixture/alias/E08.mkv")
    with patch.object(client, "info") as info, patch.object(client, "request") as send, \
            patch.object(MODULE, "PinnedPaths") as guard:
        client.delete(digest, False)
        info.assert_not_called()
        guard.assert_not_called()
        send.reset_mock()
        pins = guard.return_value.__enter__.return_value
        pins.resolve.side_effect = lambda p: p
        info.return_value = [row]
        pins.recheck.side_effect = RuntimeError("mount changed")
        try:
            client.delete(digest, True)
        except (RuntimeError, MODULE.QbtError):
            pass
        else:
            raise AssertionError("deleted after mount changed")
        pins.recheck.side_effect = None
        info.side_effect = [[row], [dict(row, content_path="/media/fixture/alias/other.mkv")]]
        try:
            client.delete(digest, True)
        except MODULE.QbtError:
            pass
        else:
            raise AssertionError("deleted after content path changed")
        send.assert_not_called()
        info.side_effect = None
        client.delete(digest, True)
        guard.assert_called_with([Path(row["save_path"]), Path(row["content_path"])], write=True)
        send.assert_called_once_with("POST", "/api/v2/torrents/delete", {"hashes": digest, "deleteFiles": "true"})


def check_pinned_destination(endpoint, key):
    client = MODULE.QbtClient()
    folder = Path("/media/fixture/season")
    values = {key: str(folder), "autoTMM": "false"}
    with patch.object(MODULE, "PinnedPaths") as guard, patch.object(client, "req") as send:
        pins = guard.return_value.__enter__.return_value
        pins.recheck.side_effect = RuntimeError("mount changed")
        try:
            client.request("POST", endpoint, values)
        except MODULE.QbtError as exc:
            assert "mount changed" in str(exc)
        else:
            raise AssertionError(f"{endpoint} accepted a changed mount")
        send.assert_not_called()
        pins.recheck.side_effect = None
        pins.recheck.reset_mock()
        send.return_value.read.return_value = b"Ok."
        assert client.request("POST", endpoint, values) == "Ok."
        guard.assert_called_with([folder], write=True)
        pins.resolve.assert_called_with(folder)
        assert pins.recheck.call_count == 2
        send.assert_called_once_with(endpoint, values)


def test_reviewed_nested_release_extras():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        wrapper = root / "Release"
        screens = wrapper / "Screens"
        screens.mkdir(parents=True)
        video = wrapper / "Example.S01E06.mkv"
        reviewed = [wrapper / "Example.S01E06.mkv.nfo", screens / "screen0001.png"]
        keep = [video, wrapper / "Example.S01E06.en.srt", wrapper / "other.nfo",
                screens / "cover.png", root / "screen0002.png"]
        members = []
        for path in reviewed + keep:
            path.write_bytes(b"test")
            members.append({"name": str(path.relative_to(root)), "size": 4})

        class Client:
            def files(self, _):
                return members

        info = {"save_path": str(root), "content_path": str(wrapper)}
        assert MODULE.qbt_auxiliary_cleanup(info, Client()) == []
        with patch.dict(os.environ, {"QBT_REVIEWED_RELEASE_EXTRAS": json.dumps(list(map(str, reviewed + keep)))}):
            assert MODULE.qbt_auxiliary_cleanup(info, Client(), nested_video=video) == reviewed
            assert MODULE.qbt_auxiliary_cleanup(info, Client()) == []
            members[0]["size"] = 5
            assert MODULE.qbt_auxiliary_cleanup(info, Client(), nested_video=video) == reviewed[1:]


def test_reviewed_directory_merge_extras_are_frozen_and_scoped() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "Urzila S01 [2-6of_w0]"
        screens = root / "Screens"
        screens.mkdir(parents=True)
        paths = [
            root / "Urzila.S01E05.720p.HEVC.x265-MeGusta.nfo",
            root / "Torrent Downloaded From UIndex.txt",
            screens / "screen0001.jpg",
            screens / "screen0002.jpg",
            screens / "screen0003.jpg",
            screens / "cover.jpg",
            root / "Urzila.S01E05.mkv",
            root / "Urzila.S01E05.en.srt",
            root / "keep-this.md",
            root / "keep-this.txt",
        ]
        for path in paths:
            path.write_bytes(path.name.encode())

        plan = MODULE.plan_reviewed_directory_extras(root)
        assert {entry["path"] for entry in json.loads(plan["cleanup_entries"])} == {
            str(paths[0]), str(paths[1]), str(paths[2]), str(paths[3]), str(paths[4]),
        }
        assert plan["remove_dirs"] == []
        assert {entry["path"] for entry in plan["inventory"]} == {str(path) for path in paths} | {str(screens)}

        for path in paths[5:9]:
            path.unlink()
        plan = MODULE.plan_reviewed_directory_extras(root)
        assert plan["remove_dirs"] == [str(screens)]


def test_planner_appends_only_recognized_directory_extras() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "Series S01 [2-6of_w0]"
        screens = root / "Screens"
        screens.mkdir(parents=True)
        extras = [
            root / "Series.S01E05.nfo",
            root / "Torrent Downloaded From UIndex.txt",
            screens / "screen0001.jpg",
        ]
        preserved = [root / "notes.txt", root / "Series.S01E05.mkv", screens / "cover.jpg"]
        for path in [*extras, *preserved]:
            path.write_bytes(path.name.encode())
        row = {"cleanup_extras": "[]"}
        MODULE.append_directory_auxiliary_cleanup(row, [root])
        assert {entry["path"] for entry in MODULE.cleanup_entries(row["cleanup_extras"])} == {
            str(path) for path in extras
        }
        # A selected episode can already have a large sibling frozen for cleanup.
        sibling = preserved[1]
        row = {"cleanup_extras": "[]"}
        with patch.object(MODULE, "sha256_file", wraps=MODULE.sha256_file) as digest:
            MODULE.append_cleanup_snapshot(row, [sibling])
            MODULE.append_directory_auxiliary_cleanup(row, [root])
        expected = [sibling, *extras]
        assert row["cleanup_extras"] == MODULE.cleanup_snapshot(expected)
        reads = [call.args[0].name for call in digest.call_args_list]
        assert sorted(reads) == sorted(path.name for path in expected), reads
        sibling.write_bytes(b"x" * sibling.stat().st_size)
        try:
            MODULE.append_cleanup_snapshot(row, [sibling])
        except ValueError as exc:
            assert "changed during planning" in str(exc)
        else:
            raise AssertionError("frozen digest was silently replaced")
        try:
            MODULE.verify_cleanup_entries(row["cleanup_extras"], [])
        except ValueError as exc:
            assert "hash changed" in str(exc)
        else:
            raise AssertionError("same-size replacement accepted")


def test_directory_cleanup_regressions() -> None:
    test_remove_empty_qbt_source_directory_is_non_recursive_and_scoped()
    test_planner_appends_only_recognized_directory_extras()
    test_reviewed_directory_merge_extras_are_frozen_and_scoped()
    test_reviewed_directory_extras_apply_and_verify_exact_snapshot()
    test_reviewed_directory_extras_refuse_changed_or_qbt_owned_source()
    print("PASS reviewed directory merge cleanup and exact frozen selection")


def test_reviewed_directory_extras_apply_and_verify_exact_snapshot() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        root = base / "Urzila S01 [2-6of_w0]"
        screens = root / "Screens"
        screens.mkdir(parents=True)
        extras = [
            root / "Urzila.S01E05.720p.HEVC.x265-MeGusta.nfo",
            root / "Torrent Downloaded From UIndex.txt",
            screens / "screen0001.jpg",
            screens / "screen0002.jpg",
            screens / "screen0003.jpg",
        ]
        for path in extras:
            path.write_bytes(path.name.encode())
        plan_path = base / "reviewed-directory-cleanup.json"

        class Pins:
            def __init__(self, _paths, write=False):
                assert write is True

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def resolve(self, path):
                return Path(path)

            def recheck(self):
                return None

        class Client:
            def info(self):
                return []

        plan = MODULE.plan_reviewed_directory_extras(root)
        MODULE.save_reviewed_directory_cleanup_plan(plan_path, plan)
        with patch.object(MODULE, "PinnedPaths", Pins), patch.object(MODULE, "qbt_media_paths", lambda _infos: [base]):
            applied = MODULE.apply_reviewed_directory_extras(plan_path, Client())
            verified = MODULE.verify_reviewed_directory_extras(plan_path, Client())
        assert applied["state"] == "applied"
        assert verified["state"] == "verified"
        assert not root.exists()
        assert all(not path.exists() for path in extras)


def test_reviewed_directory_extras_refuse_changed_or_qbt_owned_source() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        root = base / "source"
        root.mkdir()
        extra = root / "torrent downloaded from tracker.txt"
        extra.write_text("tracker", encoding="utf-8")
        plan_path = base / "reviewed-directory-cleanup.json"
        plan = MODULE.plan_reviewed_directory_extras(root)
        MODULE.save_reviewed_directory_cleanup_plan(plan_path, plan)
        extra.write_text("changed tracker", encoding="utf-8")

        class Pins:
            def __init__(self, _paths, write=False):
                assert write is True

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def resolve(self, path):
                return Path(path)

            def recheck(self):
                return None

        class Client:
            def info(self):
                return []

        with patch.object(MODULE, "PinnedPaths", Pins):
            try:
                MODULE.apply_reviewed_directory_extras(plan_path, Client())
            except ValueError as exc:
                assert "changed after preview" in str(exc)
            else:
                raise AssertionError("changed cleanup source was applied")
        assert extra.read_text(encoding="utf-8") == "changed tracker"

        class OwningClient:
            def info(self):
                return [{"hash": "owned", "content_path": str(extra)}]

            def files(self, _torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": extra.name, "priority": 1}]

        with patch.object(MODULE, "PinnedPaths", Pins):
            try:
                MODULE.apply_reviewed_directory_extras(plan_path, OwningClient())
            except ValueError as exc:
                assert "qB-owned" in str(exc)
            else:
                raise AssertionError("qB-owned cleanup source was applied")
        assert extra.exists()


def test_qbt_move_detaches_before_cleanup_sidecars() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        save_path = root / "download" / "Example S01 batch"
        save_path.mkdir(parents=True)
        source = save_path / "Example.S01E01.mkv"
        source.write_bytes(b"verified episode payload")
        sidecar = save_path / "[TGx]Downloaded from tracker.txt"
        sidecar.write_bytes(b"metadata")
        destination_dir = root / "library" / "Example S01 [1Ew0]"
        destination = destination_dir / source.name
        media_size = source.stat().st_size

        class SidecarQbt:
            def __init__(self) -> None:
                self.removed = False
                self.save_path = save_path
                self.paths = [source, sidecar]

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "sidecar-test"):
                    return []
                return [{
                    "hash": "sidecar-test",
                    "name": "Example S01 batch",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(self.save_path),
                    "content_path": str(self.save_path),
                    "size": media_size,
                }]

            def files(self, _torrent_hash: str) -> list[dict[str, object]]:
                if self.removed:
                    return []
                return [
                    {"name": path.name, "size": path.stat().st_size, "priority": 1}
                    for path in self.paths if path.exists()
                ]

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                relocated: list[Path] = []
                for path in self.paths:
                    target = location / path.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    path.rename(target)
                    relocated.append(target)
                self.paths = relocated
                self.save_path = location

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        row = {
            "status": "apply",
            "action": "move_remove_qbt",
            "hash": "sidecar-test",
            "source": str(source),
            "source_size": str(media_size),
            "destination_dir": str(destination_dir),
            "destination": str(destination),
            "rename_from": "",
            "cleanup_path": "",
            "cleanup_extras": MODULE.cleanup_snapshot([sidecar]),
            "merge_plan": "",
            "merge_sources": "",
            "batch_members": "[]",
            "batch_cleanup_dirs": "[]",
        }
        original_integrity = MODULE.verify_media_integrity
        original_sleep = MODULE.time.sleep

        MODULE.verify_media_integrity = MODULE.sha256_file
        MODULE.time.sleep = lambda _seconds: None
        try:
            qbt = SidecarQbt()
            applied = MODULE.apply_rows(qbt, [row])
            assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]
            assert qbt.removed and destination.is_file() and not sidecar.exists()
            receipt = json.loads(applied[0]["detail"].split("; removed_extras=")[1])
            expected = json.loads(row["cleanup_extras"])
            expected[0]["path"] = str(destination_dir / sidecar.name)
            assert receipt == expected
            assert MODULE.verify_rows(qbt, [row], applied) == 0
        finally:
            MODULE.verify_media_integrity = original_integrity
            MODULE.time.sleep = original_sleep


def test_western_download_alias_duplicate() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        stage = root / "_ws2sort"
        alias = root / "Downloads" / "_ws2sort"
        alias.parent.mkdir()
        stage.mkdir()
        alias.symlink_to(stage)
        source = alias / "Animal.Oddballs.S01E03.1080p.HEVC.x265-MeGusta[EZTVx.to].mkv"
        keeper = stage / "Animal Oddballs S01 [3-3of_w0]" / source.name.replace("1080p", "720p")
        keeper.parent.mkdir()
        source.write_bytes(b"larger")
        keeper.write_bytes(b"keep")
        row = dict(status="apply", action="delete_qbt_duplicate", hash="abc", source=str(source),
                   source_size="6", cleanup_path=str(keeper), cleanup_size="4", cleanup_extras="[]")

        class Client:
            detached = False
            shared = False
            swap = False

            def info(self, digest=None):
                if self.detached:
                    return []
                item = dict(hash="abc", name=source.name, content_path=str(source), progress=1,
                            amount_left=0, size=6, save_path=str(alias))
                if self.shared and digest is None:
                    return [item, dict(item, hash="other", content_path=str(stage / source.name))]
                return [item]

            def files(self, digest):
                return [dict(name=source.name, size=6, priority=1)]

            def delete(self, digest, delete_files):
                assert digest == "abc" and not delete_files
                self.detached = True
                if self.swap:
                    source.rename(stage / "original")
                    source.write_bytes(b"change")

        def missing_cached_receipt(path: Path, *, cache_only: bool = False) -> None:
            assert cache_only, "Western duplicate keeper verification must not start a full decode"
            raise ValueError(f"No matching full-decode receipt: {path}")

        with patch.object(MODULE, "WESTERN_FINAL", root / "_ws"), \
                patch.object(MODULE, "WESTERN_DOWNLOAD_ALIAS", alias), \
                patch.object(MODULE, "english_subtitle_status", return_value=None) as english, \
                patch.object(MODULE, "verify_media_integrity", missing_cached_receipt), \
                patch.object(MODULE, "PinnedPaths") as guard:
            pins = guard.return_value
            pins.resolve.side_effect = lambda path: path.resolve(strict=True)
            client = Client()
            client.shared = True
            assert MODULE.apply_rows(client, [row], pins=pins)[0]["result"] == "error"
            assert not client.detached and source.exists()
            client.shared = False
            with patch.object(MODULE, "WESTERN_FINAL", root / "wrong" / "_ws"):
                assert MODULE.apply_rows(client, [row], pins=pins)[0]["result"] == "error"
                assert not client.detached
            client.swap = True
            assert MODULE.apply_rows(client, [row], pins=pins)[0]["result"] == "error"
            assert client.detached and source.read_bytes() == b"change"
            source.unlink()
            (stage / "original").rename(source)
            client = Client()
            result = MODULE.apply_rows(client, [row], pins=pins)[0]
            assert result["result"] == "deleted_qbt_and_file", result
            assert client.detached and not source.exists() and keeper.read_bytes() == b"keep"
            english.assert_not_called()

            source = alias / "Miraculous.Tales.Of.Ladybug.and.Cat.Noir.S06E23.1080p.HEVC.x265-MeGusta[EZTVx.to].mkv"
            source.write_bytes(b"larger")
            client = Client()
            with patch.object(MODULE, "ANIME_STAGING", root / "_as-new"):
                for label in ("Other S06", "Miraculous Tales of Ladybug and Cat Noir S05",
                              "Miraculous Tales of Ladybug and Cat Noir S06"):
                    keeper = MODULE.ANIME_STAGING / (label + " [23-23of26Ew0]=check") / source.name.replace("1080p", "720p")
                    keeper.parent.mkdir(parents=True)
                    keeper.write_bytes(b"keep")
                    row.update(source=str(source), cleanup_path=str(keeper))
                    result = MODULE.apply_rows(client, [row], pins=pins)[0]
                    if label != "Miraculous Tales of Ladybug and Cat Noir S06":
                        assert result["result"] == "error" and not client.detached and source.exists()
                assert result["result"] == "deleted_qbt_and_file", result
                assert not source.exists() and keeper.read_bytes() == b"keep"


def test_qbt_duplicate_delete_waits_for_async_removal() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        save_path = root / "download"
        save_path.mkdir()
        source = save_path / "Example.S01E01.mkv"
        source.write_bytes(b"larger duplicate payload")
        keeper = root / "library" / "Example S01 [1Ew0]" / "Example.S01E01.mkv"
        keeper.parent.mkdir(parents=True)
        keeper.write_bytes(b"keeper payload")
        extra = keeper.with_name("Example.S01E01.OV.mkv")
        extra.write_bytes(b"library duplicate")
        blocked = keeper.with_name("Example.S01E01.Z.mkv")
        blocked.write_bytes(b"retained duplicate")

        class DelayedDeleteQbt:
            def __init__(self) -> None:
                self.delete_requested = False
                self.polls_after_delete = 0

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if torrent_hash not in (None, "delayed-delete"):
                    return []
                if self.delete_requested:
                    self.polls_after_delete += 1
                    if self.polls_after_delete >= 3:
                        source.unlink(missing_ok=True)
                        return []
                if not source.exists():
                    return []
                return [{
                    "hash": "delayed-delete",
                    "name": "Example S01 E01 duplicate",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(save_path),
                    "content_path": str(source),
                    "size": source.stat().st_size,
                }]

            def files(self, _torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": source.name, "size": source.stat().st_size, "priority": 1}]

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is True
                self.delete_requested = True

        row = {
            "status": "apply",
            "action": "delete_qbt_duplicate",
            "hash": "delayed-delete",
            "source": str(source),
            "source_size": str(source.stat().st_size),
            "destination_dir": str(keeper.parent),
            "destination": str(keeper),
            "cleanup_path": str(keeper),
            "cleanup_size": str(keeper.stat().st_size),
            "cleanup_extras": MODULE.cleanup_snapshot([extra]),
            "merge_plan": "",
            "merge_sources": "",
            "batch_members": "[]",
            "batch_keeper_plan": "[]",
            "batch_cleanup_dirs": "[]",
        }
        original_integrity = MODULE.verify_media_integrity
        original_sleep = MODULE.time.sleep

        def missing_cached_receipt(path: Path, *, cache_only: bool = False) -> None:
            assert cache_only, "duplicate keeper verification must not start a full decode"
            raise ValueError(f"No matching full-decode receipt: {path}")

        MODULE.verify_media_integrity = missing_cached_receipt
        MODULE.time.sleep = lambda _seconds: None
        try:
            qbt = DelayedDeleteQbt()
            with patch.object(MODULE, "PinnedPaths") as guard:
                pins = guard.return_value.__enter__.return_value
                pins.recheck.side_effect = RuntimeError("mount changed")
                try:
                    MODULE.apply_rows(qbt, [row], pins=pins)
                except RuntimeError as exc:
                    assert str(exc) == "mount changed"
                pins.recheck.assert_called()
                assert not qbt.delete_requested and source.exists() and keeper.exists()
            applied = MODULE.apply_rows(qbt, [row])
            assert applied[0]["result"] == "deleted_qbt_and_file", applied[0]
            assert qbt.polls_after_delete >= 3 and not source.exists() and keeper.is_file()
            assert not extra.exists()
            assert json.loads(applied[0]["detail"].split("; removed_extras=")[1]) == json.loads(row["cleanup_extras"])
            assert MODULE.verify_rows(qbt, [row], applied) == 0
            # Simulate a failure after the first unlink. No receipt for the survivor.
            source.write_bytes(b"larger duplicate payload")
            extra.write_bytes(b"library duplicate")
            row["cleanup_extras"] = MODULE.cleanup_snapshot([extra, blocked])
            unlink = Path.unlink

            def fail_second(path, **kwargs):
                if path == blocked:
                    raise OSError("second cleanup failed")
                unlink(path, **kwargs)

            with patch.object(Path, "unlink", fail_second):
                failed = MODULE.apply_rows(DelayedDeleteQbt(), [row])[0]
            assert failed["result"] == "error" and blocked.is_file() and not extra.exists()
            assert json.loads(failed["detail"].split("; removed_extras=")[1]) == json.loads(row["cleanup_extras"])[:1]
        finally:
            MODULE.verify_media_integrity = original_integrity
            MODULE.time.sleep = original_sleep


def test_ludwig_special_keeps_regular_coverage() -> None:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        old = root / "Ludwig S02 [4of_w0]"
        old.mkdir()
        for episode in range(1, 5):
            (old / f"Ludwig.S02E{episode:02}.720p.mkv").touch()
        special = root / "Ludwig.S02E00.Christmas.Special.2026.720p.HEVC.x265-MeGusta.mkv"
        special.touch()
        with patch.object(MODULE, "matching_dirs", return_value=[old]):
            rule = MODULE.Rule("generic_live_action_episode", "live_action_episode",
                               root, "Ludwig", ("Ludwig",), 2, 0)
            target, _, rename_from, _, _ = MODULE.destination_for(rule, special)
            assert target == old and rename_from is None, target
            rule = MODULE.Rule("generic_live_action_episode", "live_action_episode",
                               root, "Ludwig", ("Ludwig",), 2, 5)
            assert MODULE.destination_for(rule, additional_episodes={0})[0].name == "Ludwig S02 [5of_w0]"
            with patch.object(MODULE, "episode_set", return_value={0, 1, 2, 3, 4}):
                assert MODULE.destination_for(rule)[0].name == "Ludwig S02 [5of_w0]"


def test_ludwig_untagged_keeper() -> None:
    with tempfile.TemporaryDirectory() as folder:
        paths = [Path(folder) / f"Ludwig.S02E00.Christmas.Special.2026.{p}p.HEVC.x265-MeGusta[EZTVx.to].mkv"
                 for p in (720, 1080)]
        for i, path in enumerate(paths, 1):
            path.write_bytes(b"x" * i)
        pairs = [({"name": path.name, "hash": str(i)}, path) for i, path in enumerate(paths)]
        stream = dict(index=2, codec="subrip", language="", forced=False)
        receipt = dict(english_subtitle_streams=[], subtitle_streams=[stream])
        with patch.object(MODULE, "destination_for", return_value=(folder,)), \
                patch.object(MODULE, "planner_keeper_pass") as verify, \
                patch.object(MODULE, "inspect_cached_receipt", return_value=receipt), \
                patch.object(MODULE, "PinnedPaths") as pins, \
                patch("inspect_embedded_subtitle.inspect_embedded_subtitle") as inspect:
            pins.return_value.__enter__.return_value.resolve.return_value = paths[0]
            inspect.return_value = dict(english_signal=True, cue_count=1217)
            assert MODULE.qbt_episode_duplicate_losers(pairs) == {"1": paths[0]}
            verify.assert_called_once_with(paths[0])
            inspect.assert_called_once()
            for forced, signal, cues in ((True, True, 1217), (False, False, 1217), (False, True, 3)):
                verify.reset_mock()
                stream["forced"] = forced
                inspect.return_value = dict(english_signal=signal, cue_count=cues)
                MODULE.qbt_episode_duplicate_losers(pairs)
                assert verify.call_count == 2


def test_animal_oddballs_untagged_default() -> None:
    with tempfile.TemporaryDirectory() as folder:
        staging = Path(folder) / "_ws2sort"
        staging.mkdir()
        paths = [staging / f"Animal.Oddballs.S01E03.{p}p.HEVC.x265-MeGusta[EZTVx.to].mkv"
                 for p in (720, 1080)]
        for i, path in enumerate(paths, 1):
            path.write_bytes(b"x" * i)
        pairs = [({"name": path.name.split("[")[0].replace(".", " "), "hash": str(i)}, path)
                 for i, path in enumerate(paths)]
        tracks = [dict(index=i, codec="subrip", language="", forced=False, default=i == 2)
                  for i in range(2, 27)]
        receipt = dict(english_subtitle_streams=[], subtitle_streams=tracks)
        with patch.object(MODULE, "destination_for", return_value=(folder,)), \
                patch.object(MODULE, "planner_keeper_pass") as verify, \
                patch.object(MODULE, "inspect_cached_receipt", return_value=receipt), \
                patch.object(MODULE, "PinnedPaths") as pins, \
                patch("inspect_embedded_subtitle.inspect_embedded_subtitle") as inspect:
            pins.return_value.__enter__.return_value.resolve.return_value = paths[0]
            inspect.return_value = dict(english_signal=True, cue_count=565)
            assert MODULE.qbt_episode_duplicate_losers(pairs) == {"1": paths[0]}
            verify.assert_called_once_with(paths[0])
            assert inspect.call_args.args == (paths[0], 2)
            for first, second, signal in ((False, False, True), (True, True, True), (True, False, False)):
                tracks[0]["default"], tracks[1]["default"] = first, second
                inspect.return_value = dict(english_signal=signal, cue_count=565)
                verify.reset_mock()
                MODULE.qbt_episode_duplicate_losers(pairs)
                assert verify.call_count == 2


def test_gift_season_year_not_repeated() -> None:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        rule = MODULE.Rule("generic_live_action_episode", "live_action_episode",
                           root, "Gift 2026", ("Gift 2026",), 1, 8)
        for year in ("", " 2026", " 2027"):
            old = root / f"Gift 2026 S01{year} [4-4of_w0]"
            old.mkdir()
            (old / "Gift.2026.S01E04.1080p.HEVC.x265-MeGusta.mkv").touch()
            with patch.object(MODULE, "matching_dirs", return_value=[old]):
                target = MODULE.destination_for(rule)[0]
            suffix = " 2027" if year == " 2027" else ""
            assert target.name == f"Gift 2026 S01{suffix} [4-4,8of_w0]", target


def test_gift_forced_default_is_not_dialogue() -> None:
    path = Path("/example/Gift.2026.S01E08.720p.HEVC.x265-MeGusta[EZTVx.to].mkv")
    tracks = [dict(index=i, codec="subrip", language="", forced=i == 2, default=i == 2)
              for i in range(2, 37)]
    receipt = dict(english_subtitle_streams=[], subtitle_streams=tracks)
    with patch.object(MODULE, "inspect_cached_receipt", return_value=receipt), \
            patch.object(MODULE, "PinnedPaths") as pins, \
            patch("inspect_embedded_subtitle.inspect_embedded_subtitle") as inspect:
        pins.return_value.__enter__.return_value.resolve.return_value = path
        inspect.return_value = dict(english_signal=True, cue_count=1047)
        assert MODULE.english_subtitle_status(path, check_untagged=True)
        assert inspect.call_args.args == (path, 3)
        inspect.return_value = dict(english_signal=False, cue_count=1047)
        assert not MODULE.english_subtitle_status(path, check_untagged=True)
        inspect.reset_mock()
        tracks[1]["language"] = "ita"
        assert not MODULE.english_subtitle_status(path, check_untagged=True)
        inspect.assert_not_called()


def test_jet_lag_moving_sibling_defers_only_same_episode():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        infos = []
        sources = {}
        for n, (ep, resolution) in enumerate(((4, 720), (4, 1080), (5, 720))):
            title = f"Jet Lag The Game 2022 S20E{ep:02} {resolution}p HEVC x265-MeGusta"
            source = root / (title.replace(" ", ".") + ".mkv")
            source.write_bytes(b"1")
            digest = str(n) * 40
            sources[digest] = source
            infos.append(dict(hash=digest, name=title, state="moving" if not n else "queuedUP",
                              size=1, progress=1, amount_left=0, save_path=str(root), content_path=str(source)))
        with patch.object(MODULE, "rule_for", return_value=None), patch.object(
                MODULE, "qbt_video_entries", return_value=[{}]), redirect_stdout(io.StringIO()):
            rows = MODULE.build_plan(object(), infos, {}, sources, library_index_ready=True)
            def selected():
                row, = MODULE.build_plan(object(), infos, {}, sources, library_index_ready=True,
                                         plan_hashes=infos[1]["hash"])
                return row

            assert "moving" in selected()["reason"]
            infos[0]["state"] = "stalledUP"
            assert "moving" not in selected()["reason"]
        assert len(rows) == 3
        for row in rows:
            assert ("moving" in row["reason"]) == ("S20E04" in row["qbt_name"]), row
            assert row["status"] == "review"


def test_grouped_elf_uses_verified_library_instead_of_intermediate_asw():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        season = root / "Tensei Elf S01 [1of_w0]"
        season.mkdir()
        kept = season / "[SubsPlease] Tensei Elf - 01 (480p) [C534D535].mkv"
        asw = root / "[ASW] Tensei Elf - 01 [1080p HEVC][F2652429].mkv"
        toon = root / (MODULE.TENSEI_ELF_ALIASES[1].replace(" ", ".") + ".S01E01.1080p.MSubs-ToonsHub.mkv")
        kept.write_bytes(b"1")
        asw.write_bytes(b"22")
        toon.write_bytes(b"333")
        sources = {"a" * 40: asw, "b" * 40: toon}
        infos = [dict(hash=h, name=p.name, size=p.stat().st_size, progress=1, amount_left=0,
                      save_path=str(root), content_path=str(p)) for h, p in sources.items()]
        rule = MODULE.Rule("generic_anime_episode", "anime_episode", root,
                           MODULE.TENSEI_ELF_LABEL, MODULE.TENSEI_ELF_ALIASES, 1, 1)

        def plan():
            return MODULE.build_plan(object(), infos, {h: [p] for h, p in sources.items()},
                                     sources, library_index_ready=True)

        def receipt(path):
            if path != kept:
                raise ValueError("no playback receipt")
            return dict(full_decode="pass", english_subtitle_streams=[1])

        with patch.object(MODULE, "rule_for", return_value=rule) as resolve, \
                patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                patch.object(MODULE, "qbt_video_entries", return_value=[{}]), \
                patch.object(MODULE, "destination_for", side_effect=lambda r, p, **kw:
                             (season, season / p.name, None, {1}, [])), \
                patch.object(MODULE, "english_subtitle_status", return_value=True), \
                patch.object(MODULE, "verify_media_integrity") as decode, \
                patch.object(MODULE, "inspect_cached_receipt", side_effect=receipt) as cached:
            rows = plan()
            assert len(rows) == 2
            assert resolve.call_count == len(infos), resolve.call_count
            for row in rows:
                assert row["action"] == "delete_qbt_duplicate" and row["cleanup_path"] == str(kept), row
            cached.side_effect = ValueError("missing")
            assert plan()[1]["status"] == "review"
            assert resolve.call_count == 2 * len(infos), resolve.call_count
            cached.side_effect = lambda path: dict(receipt(path), english_subtitle_streams=[])
            assert plan()[1]["status"] == "review"
            cached.side_effect = receipt
            sources["c" * 40] = kept
            assert plan()[1]["status"] == "review"
            del sources["c" * 40]
            with patch.object(MODULE, "display_title", return_value="Unrelated"):
                assert plan()[1]["status"] == "review"
            with patch.object(MODULE, "release_edition_status",
                              side_effect=lambda name: "uncensored" if kept.name in name else "unknown"):
                assert plan()[1]["status"] == "review"
            decode.assert_not_called()


def test_duplicate_plan_never_starts_decode():
    with tempfile.TemporaryDirectory() as folder:
        small = Path(folder) / "[SubsPlease] Paw and Palaces - 16 (480p) [B32E7D44].mkv"
        large = Path(folder) / "[ASW] Paw and Palaces - 16 [1080p HEVC][BE2D81A0].mkv"
        small.write_bytes(b"1")
        large.write_bytes(b"22")
        pairs = [({"name": p.name, "hash": p.name}, p) for p in (large, small)]
        with patch.object(MODULE, "destination_for", return_value=(folder,)), \
                patch.object(MODULE, "verify_media_integrity") as decode, \
                patch.object(MODULE, "inspect_cached_receipt") as receipt:
            receipt.side_effect = ValueError("no cached pass")
            pending = MODULE.qbt_episode_duplicate_losers(pairs)
            decode.assert_not_called()
            assert pending == {large.name.lower(): None}
            receipt.side_effect = None
            receipt.return_value = dict(full_decode="pass", english_subtitle_streams=[1])
            assert MODULE.qbt_episode_duplicate_losers(pairs) == {large.name.lower(): small}
            receipt.return_value = dict(full_decode="pass", english_subtitle_streams=[])
            MODULE.qbt_episode_duplicate_losers(pairs)
            decode.assert_not_called()


def test_tantei_alias_duplicate_skips_destination_scan() -> None:
    with tempfile.TemporaryDirectory() as folder:
        small = Path(folder) / "[ASW] Tantei wa Mou, Shindeiru. S2 - 13 [1080p HEVC][D7A43317].mkv"
        larger = Path(folder) / "[Judas] Tanmoshi - S02E13.mkv"
        small.write_bytes(b"a")
        larger.write_bytes(b"ab")
        pairs = [({"name": p.name, "hash": p.name.lower()}, p) for p in (small, larger)]
        aliases = ("Tantei wa Mou, Shindeiru", "The Detective Is Already Dead", "Tanmoshi")
        rule = MODULE.Rule("existing_library_title_season", "anime_episode",
                           MODULE.ANIME_STAGING, ", ".join(aliases), aliases, 2, 13)
        with patch.object(MODULE, "rule_for", return_value=rule), patch.object(
            MODULE, "destination_for"
        ) as destination, patch.object(MODULE, "planner_keeper_pass", return_value=None):
            assert MODULE.qbt_episode_duplicate_losers(pairs) == {larger.name.lower(): None}
            destination.assert_not_called()


def test_ace_finale_cross_group() -> None:
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    with TemporaryDirectory() as folder:
        preferred = Path(folder) / "[SubsPlease] Ace of Diamond Act II S2 - 25 (480p) [65733CF2].mkv"
        repack = Path(folder) / "Ace.of.the.Diamond.S04E25.Ace.of.the.Diamond.REPACK.1080p.MSubs-ToonsHub.mkv"
        preferred.write_bytes(b"1")
        repack.write_bytes(b"22")
        pairs = [({"name": p.name, "hash": p.name.lower()}, p) for p in (repack, preferred)]
        with patch.object(MODULE, "destination_for", return_value=(folder,)), \
                patch.object(MODULE, "planner_keeper_pass") as verify, \
                patch.object(MODULE, "english_subtitle_status", return_value=True):
            assert MODULE.rule_for(None, *pairs[0]).total == 25
            assert MODULE.qbt_episode_duplicate_losers(pairs) == {repack.name.lower(): preferred}
            verify.assert_called_once_with(preferred)
            judas = Path(folder) / "[Judas] Dia no Ace - S04E25.mkv"
            judas.write_bytes(b"33")
            pairs[0] = ({"name": judas.name, "hash": "judas"}, judas)
            verify.reset_mock()
            assert MODULE.rule_for(None, *pairs[0]).total == 25
            assert MODULE.qbt_episode_duplicate_losers(pairs) == {"judas": preferred}
            verify.assert_called_once_with(preferred)


def test_dandivine_batch_uses_existing_title():
    name = "[Judas] Juuou Bushin Dandivine (Dandivine) (Season 01) [1080p][HEVC x265 10bit][Multi-Subs]"
    display, aliases = MODULE.known_anime_aliases(MODULE.display_title(name))
    assert display == "Juuou Mujin Dandivine, Dandivine", display
    assert "Juuou Bushin Dandivine" in aliases
    assert "dandivine" in MODULE.library_title_hints([{"name": name}])


def test_zombie_batch_alias_uses_existing_staging_season():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        anime_final = root / "_as"
        anime_staging = root / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        existing = anime_staging / "Zombie Sagashitemasu, I'm Looking for a Zombie S01 2026 [12of_w0]=check"
        existing.mkdir()
        for episode in range(1, 13):
            (existing / f"Zombie.S01E{episode:02d}.mkv").write_bytes(b"episode")

        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        try:
            batch = (
                "[Judas] #Zombie Sagashitemasu (#I`m Looking for a Zombie) "
                "(Season 01) [1080p][HEVC x265 10bit][Dual-Audio][Multi-Subs]"
            )
            display, aliases = MODULE.known_anime_aliases(MODULE.display_title(batch))
            assert display == "Zombie Sagashitemasu, I'm Looking for a Zombie"
            hints = MODULE.library_title_hints([{"name": batch}])
            assert MODULE.norm("Zombie Sagashitemasu") in hints
            assert MODULE.norm("I'm Looking for a Zombie") in hints
            rule = MODULE.Rule(
                "generic_anime_batch", "anime_batch", anime_final,
                display, aliases, 1, 12,
                total=12,
            )
            destination, _, rename_from, _, merge_sources = MODULE.destination_for(
                rule, anime_staging / "[Judas] Zombie - S01E01.mkv",
            )
            assert destination == anime_final / "Zombie Sagashitemasu, I'm Looking for a Zombie S01 2026 [12Ew0]"
            assert rename_from == existing
            assert merge_sources == []
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging


def test_dark_summoner_episode_routes_to_existing_season_not_omake_folder():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        anime_final = root / "_as"
        anime_staging = root / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        existing = anime_staging / (
            "Dark Summoner to Dekiteiru, I'm Dating a Dark Summoner "
            "S01 2026 [12of_w0]=check"
        )
        existing.mkdir()
        for episode in range(1, 13):
            (existing / f"[SubsPlease] Dark Summoner to Dekiteiru - {episode:02d} (480p).mkv").touch()
        omake = anime_staging / "Dark Summoner to Dekiteiru - Omake Shorts S01 [7-8of_w0]"
        omake.mkdir()
        (omake / "[SubsPlease] Dark Summoner to Dekiteiru - Omake Shorts - 07 (480p).mkv").touch()
        (omake / "[SubsPlease] Dark Summoner to Dekiteiru - Omake Shorts - 08 (480p).mkv").touch()

        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        try:
            name = "[Judas] Dark Summoner - S01E11.mkv"
            display, aliases = MODULE.known_anime_aliases(MODULE.display_title(name))
            assert display == "Dark Summoner to Dekiteiru, I'm Dating a Dark Summoner", display
            rule = MODULE.Rule(
                "contextual_anime_episode", "anime_episode", anime_staging,
                display, aliases, 1, 11,
            )
            alias_rows = [
                {
                    "active": "yes",
                    "mapping_type": "alias_append",
                    "season": "1",
                    "canonical_title": "Dark Summoner to Dekiteiru, I'm Dating a Dark Summoner",
                    "alias": alias,
                }
                for alias in (
                    "Dark Summoner to Dekiteiru",
                    "I'm Dating a Dark Summoner",
                    "Dark Summoner to Dekiteiru - Omake Shorts",
                )
            ]
            with patch.object(MODULE, "manual_alias_rows", return_value=alias_rows):
                expanded = MODULE.expand_manual_rule_aliases(rule)
            main_eleven = existing / "[SubsPlease] Dark Summoner to Dekiteiru - 11 (480p).mkv"
            assert MODULE.episode_files(
                existing, 1, 11, expanded.aliases, auxiliary_scope="main",
            ) == [main_eleven]
            assert MODULE.requires_uncensored_edition(expanded.aliases)
            assert MODULE.release_edition_status(main_eleven.name) == "censored"
            judas_source = anime_staging / name
            judas_source.write_bytes(b"unknown edition")
            assert MODULE.choose_episode_keeper(
                "Judas", judas_source.stat().st_size, [main_eleven], judas_source.name,
                source_path=judas_source, strict_uncensored=True,
            ) == ("review", None, [])
            assert MODULE.choose_qbt_episode_keeper([
                ({"name": judas_source.name}, judas_source, "Judas"),
                ({"name": main_eleven.name}, main_eleven, "SubsPlease"),
            ]) is None
            omake_seven = omake / "[SubsPlease] Dark Summoner to Dekiteiru - Omake Shorts - 07 (480p).mkv"
            assert MODULE.episode_files(
                omake, 1, 7, expanded.aliases, auxiliary_scope="main",
            ) == []
            assert MODULE.episode_files(
                omake, 1, 7, expanded.aliases, auxiliary_scope="omake",
            ) == [omake_seven]
            destination, _, rename_from, _, merge_sources = MODULE.destination_for(
                expanded, judas_source,
            )
            assert destination == existing
            assert rename_from is None
            assert merge_sources == []
            omake_rule = MODULE.Rule(
                expanded.key, expanded.kind, expanded.root, expanded.display,
                expanded.aliases, expanded.season, 7, year=expanded.year,
                total=expanded.total,
            )
            omake_source = anime_staging / "[SubsPlease] Dark Summoner Omake Shorts - 07.mkv"
            omake_destination, _, omake_rename_from, _, omake_merge_sources = (
                MODULE.destination_for(omake_rule, omake_source)
            )
            assert omake_destination == omake
            assert omake_rename_from is None
            assert omake_merge_sources == []
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging


def test_single_qbt_candidate_skips_duplicate_probes() -> None:
    source = Path("/downloads/Example.Show.S01E01.mkv")
    with patch.object(Path, "is_file", side_effect=AssertionError("unexpected duplicate probe")):
        assert MODULE.qbt_episode_duplicate_losers([({"name": source.name}, source)]) == {}

    # Distinct episodes in a season cannot collide with each other in qB.
    candidates = []
    rules = []
    for episode in (13, 14, 33, 34):
        path = Path(f"/downloads/Kiff S02E{episode} 1080p.mkv")
        candidates.append(({"name": path.name}, path))
        rules.append(MODULE.Rule("kiff", "anime_episode", MODULE.ANIME_STAGING,
                                 "Kiff", ("Kiff",), 2, episode))
    with patch.object(Path, "is_file", return_value=True), patch.object(
        MODULE, "rule_for", side_effect=rules
    ), patch.object(MODULE, "destination_for") as destination:
        assert MODULE.qbt_episode_duplicate_losers(candidates) == {}
        destination.assert_not_called()


def test_qbt_episode_duplicate_losers_preserves_omake_scope_and_uncertain_editions() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        main_episode = root / "[ToonsHub] Dark Summoner to Dekiteiru S01E06.mkv"
        omake_small = root / "[SubsPlease] Dark Summoner to Dekiteiru Omake Shorts - 06 (480p).mkv"
        omake_large = root / "[ToonsHub] Dark Summoner to Dekiteiru Omake Shorts S01E06 (1080p).mkv"
        main_episode.write_bytes(bytes(300))
        omake_small.write_bytes(bytes(100))
        omake_large.write_bytes(bytes(200))
        candidates = [
            ({"hash": "main", "name": main_episode.name}, main_episode),
            ({"hash": "omake-small", "name": omake_small.name}, omake_small),
            ({"hash": "omake-large", "name": omake_large.name}, omake_large),
        ]
        original_rule_for = MODULE.rule_for
        original_destination_for = MODULE.destination_for
        original_integrity = MODULE.planner_keeper_pass
        original_english_status = MODULE.english_subtitle_status
        try:
            MODULE.rule_for = lambda _client, _info, _path: MODULE.Rule(
                "dark-summoner-test", "anime_episode", root,
                "Dark Summoner to Dekiteiru", ("Dark Summoner to Dekiteiru",), 1, 6,
            )
            MODULE.destination_for = lambda _rule, _source: (
                root / "Dark Summoner to Dekiteiru S01 [12of_w0]",
                root / "Dark Summoner to Dekiteiru S01 [12of_w0]",
                None,
                set(),
                [],
            )
            MODULE.planner_keeper_pass = MODULE.sha256_file
            MODULE.english_subtitle_status = lambda _path, **kwargs: True
            assert MODULE.episode_files(
                root, 1, 6,
                ("Dark Summoner to Dekiteiru", "I'm Dating a Dark Summoner"),
            ) == [main_episode]
            assert MODULE.episode_files(
                root, 1, 6,
                ("Dark Summoner to Dekiteiru Omake Shorts",),
            ) == [omake_small, omake_large]
            assert MODULE.qbt_episode_duplicate_losers(candidates) == {}
        finally:
            MODULE.rule_for = original_rule_for
            MODULE.destination_for = original_destination_for
            MODULE.planner_keeper_pass = original_integrity
            MODULE.english_subtitle_status = original_english_status


def test_complete_short_judas_titles():
    aliases = ("Ao no Hako", "Blue Box")
    assert MODULE.judas_has_expanded_title("[Judas] Ao no Hako - S02E12.mkv", aliases)
    assert not MODULE.judas_has_expanded_title("[Judas] Hako - S02E12.mkv", aliases)
    assert not MODULE.judas_has_expanded_title("[Judas] Ao no Hako - S02E12.mkv", ("Other",))
    assert not MODULE.judas_has_expanded_title("[Judas] Ao no Hako Omake - S02E12.mkv", aliases)
    assert not MODULE.judas_has_expanded_title("[Judas] Shinja Zero - S01E12.mkv", ("Shinja Zero",))


def test_revision_limit_uses_smallest_release():
    def pick(sizes):
        rows = [(f"Show - 01v{version}.mkv", size, None, False) for version, size in sizes]
        return MODULE.release_version(MODULE.version_candidate(rows)[0])

    assert pick([(1, 100), (2, 109), (3, 119)]) == 2
    assert pick([(1, 200), (2, 109), (3, 100), (10, 110)]) == 10
    assert pick([(10, 111), (9, 110), (1, 100)]) == 9
    assert MODULE.release_version("Example.S01E01.V10.mkv") == 10
    assert MODULE.release_version("Show S10E01.mkv") == 1


def test_comma_in_western_title_keeps_nested_gap_in_existing_season():
    with tempfile.TemporaryDirectory() as folder:
        final = Path(folder) / "_ws"
        staging = final.parent / "_ws2sort"
        season = staging / "I, Jack Wright S02 2026 [-4,6of6Ew0]"
        release = season / "I.Jack.Wright.S02.1080p.WEB.H264-MIXED"
        release.mkdir(parents=True)
        source = release / "I.Jack.Wright.S02E05.1080p.AMZN.WEB-DL.DDP5.1.H264-playWEB.mkv"
        source.touch()
        for ep in (1, 2, 3, 4, 6):
            (season / f"I.Jack.Wright.S02E{ep:02}.mkv").touch()
        with patch.object(MODULE, "WESTERN_FINAL", final):
            rule = MODULE.rule_for(None, {"name": release.name, "save_path": str(season)}, source)
            assert MODULE.destination_for(rule, source)[0] == final / "I, Jack Wright S02 2026 [6Ew0]"
            with patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": json.dumps([str(season)])}):
                assert MODULE.destination_for(rule, source)[0] == season
            assert not MODULE.matching_dirs(staging, ("I Jack Wright",), 1)
            assert not MODULE.matching_dirs(staging, ("Jack Wright",), 2)


def test_year_tagged_pack_fills_existing_western_gap():
    with tempfile.TemporaryDirectory() as folder:
        final = Path(folder) / "_ws"
        staging = final.parent / "_ws2sort"
        season = staging / "Anna Pigeon S01 [-4,6-10of10Ew0]"
        release = season / "Anna.Pigeon.2026.S01.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA"
        release.mkdir(parents=True)
        source = release / "Anna.Pigeon.S01E05.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA.mkv"
        source.touch()
        for ep in range(1, 11):
            if ep != 5:
                (season / f"Anna.Pigeon.S01E{ep:02}.mkv").touch()
        info = {"name": release.name.replace(".", " ")}
        with patch.object(MODULE, "WESTERN_FINAL", final):
            rule = MODULE.rule_for(None, info, source)
            assert rule.total == 10, rule
            assert MODULE.destination_for(rule, source)[0] == final / "Anna Pigeon S01 [10Ew0]"
            with patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": json.dumps([str(season)])}):
                assert MODULE.destination_for(rule, source)[0] == season
            for other in (release / "Other.S01E05.mkv", staging / source.name,
                          release / "Anna.Pigeon.S02E05.mkv"):
                assert MODULE.rule_for(None, info, other).display == "Anna Pigeon 2026"
            (staging / "Anna Pigeon 2010 S01 [2of_w0]").mkdir()
            try:
                MODULE.destination_for(rule, source)
            except ValueError as exc:
                assert "matching parent" in str(exc)
            else:
                raise AssertionError("ambiguous year must not trigger a merge")


def test_nested_western_gap_uses_audited_total():
    with tempfile.TemporaryDirectory() as folder:
        final = Path(folder) / "_ws"
        staging = final.parent / "_ws2sort"
        season = staging / "Boots S01 [-3,5-8of_w0]"
        release = season / "www.UIndex.org - Boots.S01E04.720p.HEVC.x265-MeGusta"
        release.mkdir(parents=True)
        source = release / "Boots.S01E04.720p.HEVC.x265-MeGusta.mkv"
        source.touch()
        for ep in (1, 2, 3, 5, 6, 7, 8):
            (season / f"Boots.S01E{ep:02}.mkv").touch()
        with patch.object(MODULE, "WESTERN_FINAL", final), patch.object(
            MODULE, "matching_dirs",
            side_effect=lambda root, *_, **__: [season] if root == staging else [],
        ):
            rule = MODULE.rule_for(None, {"name": source.stem}, source)
            assert MODULE.destination_for(rule, source)[0] == final / "Boots S01 [8Ew0]"
            with patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": json.dumps([str(season)])}):
                assert MODULE.destination_for(rule, source)[0] == season
            for name, expected in (("Boarders S02E01", 6), ("Boarders S03E01", 6),
                                   ("Blue Lights S02E02 480p x264-mSD", 6),
                                   ("Blue Lights S05E02", None),
                                   ("Boarders S01E01", None), ("New Boots S01E04", None)):
                other = MODULE.rule_for(None, {"name": name}, staging / (name + ".mkv"))
                assert other.total == expected, other


def test_exact_plan_keeps_other_owner_paths():
    with tempfile.TemporaryDirectory() as folder:
        staging = Path(folder) / "_ws2sort"
        season = staging / "The Altruists S01 2026 [-5,7-8of8Ew0]=check"
        release = season / "Release"
        release.mkdir(parents=True)
        source = release / "The Altruists S01E06 The Duck.mkv"
        source.touch()
        for ep in (1, 2, 3, 4, 5, 7, 8):
            (season / f"The.Altruists.S01E{ep:02}.mkv").touch()
        rule = MODULE.Rule("generic_live_action_episode", "live_action_episode",
                           staging, "The Altruists", ("The Altruists",), 1, 6)
        final = Path(folder) / "_ws"
        with patch.object(MODULE, "WESTERN_FINAL", final), patch.object(
            MODULE, "matching_dirs",
            side_effect=lambda root, *_, **__: [season] if root == staging else [],
        ):
            target = final / "The Altruists S01 2026 [8Ew0]=check"
            assert MODULE.destination_for(rule, source)[0] == target
            with patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": json.dumps([str(season)])}):
                planned = MODULE.destination_for(rule, source)
                assert planned[:3] == (season, season, None), planned
                assert MODULE.destination_for(rule, staging / source.name)[0] == target

    old = Path("/staging/Hotel Inhumans S02 2026 [12of_w0]=check")
    new = old.with_name("Hotel Inhumans S02 2026 [13of_w0]=check")
    assert not MODULE.defer_marker(old, new)
    with patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": json.dumps([str(old)])}):
        assert MODULE.defer_marker(old, new)
        assert not MODULE.defer_marker(old, Path("/final") / new.name)
        assert not MODULE.defer_marker(old, new.with_name(new.name.replace("S02", "S03")))
        assert not MODULE.defer_marker(old, new.with_name(new.name + "=unc"))
        assert not MODULE.defer_marker(old, new.with_name(new.name.replace("13of_", "13E")))
    old = Path("/staging/Only Murders in the Building S06 2026 [4of10Ew0]")
    new = old.with_name(old.name.replace("4of", "-4,6of"))
    assert not MODULE.defer_marker(old, new)
    with patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": json.dumps([str(old)])}):
        assert MODULE.defer_marker(old, new)
        for marker in ("-4,6of9Ew0", "-4,6of_w0", "-4,6of10Ew1", "-3,6of10Ew0", "10Ew0"):
            assert not MODULE.defer_marker(old, new.with_name(new.name.replace("-4,6of10Ew0", marker)))
    selected = "1" * 40
    season = Path("/staging/Other Way S08 [10of_w0]=check")
    older = season / "Other.Way.S08E13.1080p.mkv"
    cleanup = dict(path=str(older), size=100, sha256="a" * 64)
    row = dict(hash=selected, status="apply", action="move_remove_qbt", delete_files="false",
               destination_dir=str(season), destination=str(season / "Other.Way.S08E13.720p.mkv"),
               cleanup_extras=json.dumps([cleanup]))
    for unsafe in (dict(hash="2" * 40), dict(rename_from=str(season)), dict(merge_sources="another"),
                   dict(action="delete_qbt_duplicate"), dict(destination=str(older)),
                   dict(cleanup_extras=json.dumps([cleanup, cleanup])),
                   dict(cleanup_extras=json.dumps([dict(cleanup, path="/other")]))):
        try:
            MODULE.preserve_reviewed_edition([dict(row, **unsafe)], selected, older)
        except ValueError:
            continue
        raise AssertionError(unsafe)
    MODULE.preserve_reviewed_edition([row], selected, older)
    assert row["cleanup_extras"] == "[]" and row["delete_files"] == "false"
    rows = [dict(hash=h, name="Show S01E01", progress=1, amount_left=0)
            for h in (selected, "2" * 40)]
    with patch.object(MODULE, "source_for", return_value=None) as source, \
            patch.object(MODULE, "load_library_index"), \
            patch.object(MODULE, "qbt_paths_by_hash", return_value={}) as owners:
        client = object()
        result = MODULE.build_plan(client, infos_override=rows, plan_hashes=selected)
        assert [r["hash"] for r in result] == [selected]
        source.assert_called_once_with(client, rows[0])
        owners.assert_called_once_with(rows, client)
        for invalid in ("1", "3" * 40, selected + ",", selected + "," + selected):
            try:
                MODULE.build_plan(client, infos_override=rows, plan_hashes=invalid)
            except ValueError:
                continue
            raise AssertionError(invalid)


def test_hnime_is_held_from_generic_sorter() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "downloads" / "Example.S01E01.mkv"
        source.parent.mkdir()
        source.write_bytes(b"hnime fixture")
        info = {
            "hash": "hnime-fixture",
            "name": "Example S01E01",
            "category": "Hnime",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(source.parent),
            "content_path": str(source),
            "size": source.stat().st_size,
        }

        class HnimeQbt:
            files_calls = 0

            @staticmethod
            def info(_torrent_hash: str | None = None) -> list[dict[str, object]]:
                return [info]

            def files(self, _torrent_hash: str) -> list[dict[str, object]]:
                self.files_calls += 1
                return [{"name": source.name, "size": source.stat().st_size, "priority": 1}]

        original_load = MODULE.load_library_index
        original_duplicate_losers = MODULE.qbt_episode_duplicate_losers
        duplicate_inputs: list[list[tuple[dict[str, object], Path]]] = []
        MODULE.load_library_index = lambda *_args: None

        def record_duplicate_inputs(candidates, _client=None, *, resolved_rules=None):
            duplicate_inputs.append(candidates)
            return {}

        MODULE.qbt_episode_duplicate_losers = record_duplicate_inputs
        try:
            assert MODULE.is_hnime_scope(info, source)
            qbt = HnimeQbt()
            rows = MODULE.build_plan(qbt)
            assert duplicate_inputs == [[]], duplicate_inputs
            assert len(rows) == 1, rows
            assert rows[0]["status"] == "review", rows[0]
            assert rows[0]["reason"] == "Hnime content is reserved for the dedicated _hnime workflow", rows[0]
            assert qbt.files_calls == 0, qbt.files_calls
        finally:
            MODULE.load_library_index = original_load
            MODULE.qbt_episode_duplicate_losers = original_duplicate_losers


def test_selection_refreshes_metadata_and_priorities():
    client = MODULE.QbtClient()
    digest = "c" * 40
    video = {"name": "Sacred.Jewel.S01E05.mkv", "index": 0, "priority": 1}
    extra = {"name": "poster.jpg", "index": 1, "priority": 1}
    with patch.object(client, "json", side_effect=[[], [video, extra], [video, dict(extra, priority=0)]]), \
            patch.object(client, "req") as send:
        assert client.files(digest) == []
        assert client.files(digest) == [video, extra]
        send.return_value.read.return_value = b"Ok."
        client.request("POST", "/api/v2/torrents/filePrio", {"hash": digest, "id": "1", "priority": "0"})
        assert client.files(digest)[1]["priority"] == 0
        assert client.files(digest)[1]["priority"] == 0
        assert (client._files_calls, client._files_cache_hits) == (3, 1)


def test_qbt_file_manifest_is_cached_and_invalidated_after_rename_or_delete() -> None:
    client = object.__new__(MODULE.QbtClient)
    client._files_cache = {}
    client._files_calls = 0
    client._files_cache_hits = 0
    current = [{"name": "old.mkv", "size": 10, "priority": 1}]
    requests: list[tuple[str, str, dict[str, object]]] = []

    def fake_json(endpoint: str, values: dict[str, object] | None = None):
        assert endpoint == "/api/v2/torrents/files"
        assert values == {"hash": "manifest-test"}
        return current

    def fake_request(method: str, endpoint: str, values: dict[str, object] | None = None):
        requests.append((method, endpoint, values or {}))
        return ""

    client.json = fake_json
    client.request = fake_request
    assert client.files("MANIFEST-TEST")[0]["name"] == "old.mkv"
    current[:] = [{"name": "new.mkv", "size": 11, "priority": 1}]
    assert client.files("manifest-test")[0]["name"] == "old.mkv"
    assert (client._files_calls, client._files_cache_hits) == (1, 1)

    client.rename_file("manifest-test", "old.mkv", "new.mkv")
    assert client.files("manifest-test")[0]["name"] == "new.mkv"
    client.delete("manifest-test", False)
    assert client.files("manifest-test")[0]["name"] == "new.mkv"
    assert client._files_calls == 3, client._files_calls
    assert client._files_cache_hits == 1, client._files_cache_hits
    assert [request[1] for request in requests] == [
        "/api/v2/torrents/renameFile",
        "/api/v2/torrents/delete",
    ]


def test_source_subtree_lookup_is_bounded_and_excludes_reserved_paths():
    root = MODULE.ANIME_STAGING
    paths = [root / name for name in ("短編", "X", "release-folder", "_hnime", "../outside")]
    infos = [{"content_path": str(p / "video.mkv")} for p in paths]
    infos.append({"content_path": str(root / "ignored"), "category": "Hnime"})
    requests = []

    def snapshot(request, timeout):
        payload = json.loads(request.data)
        requests.append(payload)
        body = {"entries": [{"path": r, "dir": str(Path(r).parent)} for r in payload["roots"]]}
        if "titleHints" in payload:
            body["titleScoped"] = True
        return io.BytesIO(json.dumps(body).encode())

    try:
        with patch.dict(os.environ, MEDIA_OPS_URL="http://fixture.invalid"), patch.object(MODULE, "urlopen", snapshot):
            MODULE.load_library_index(infos, [f"title{i}" for i in range(512)])
            assert requests[0]["titleHints"] == sorted(f"title{i}" for i in range(512))
            assert requests[1:] == [{"roots": sorted(map(str, paths[:3]))}]
            assert all(MODULE.indexed_entry(p) for p in paths[:3])
    finally:
        MODULE.reset_library_index()


def test_library_snapshot_sends_batched_title_hints_and_requires_scope_ack() -> None:
    request_bodies: list[dict[str, object]] = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def read() -> bytes:
            return json.dumps({
                "titleScoped": True,
                "entries": [{
                    "path": "/library",
                    "dir": "/",
                    "base": "library",
                    "ext": "",
                    "root": "/library",
                    "rootKind": "sorted",
                    "is_dir": 1,
                    "size": 0,
                    "modifiedAt": 1787229296789,
                }],
            }).encode()

    original_urlopen = MODULE.urlopen
    original_url = os.environ.get("MEDIA_OPS_URL")

    def fake_urlopen(request, timeout: int):
        assert timeout == 60
        request_bodies.append(json.loads(request.data.decode()))
        return Response()

    MODULE.urlopen = fake_urlopen
    os.environ["MEDIA_OPS_URL"] = "http://indexer.test"
    try:
        assert MODULE.load_library_index([], ["Example Title", "example-title", "x"]) == 1
        assert len(request_bodies) == 1
        assert request_bodies[0]["titleHints"] == ["exampletitle"]
    finally:
        MODULE.urlopen = original_urlopen
        if original_url is None:
            os.environ.pop("MEDIA_OPS_URL", None)
        else:
            os.environ["MEDIA_OPS_URL"] = original_url
        MODULE.reset_library_index()


def test_legacy_library_snapshot_without_scope_ack_is_accepted_as_full_snapshot() -> None:
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def read() -> bytes:
            return json.dumps({
                "entries": [{
                    "path": "/library/show/episode.mkv",
                    "dir": "/library/show",
                    "base": "episode.mkv",
                    "ext": ".mkv",
                    "root": "/library",
                    "rootKind": "sorted",
                    "is_dir": 0,
                    "size": 100,
                    "modifiedAt": 1787229296789,
                }],
            }).encode()

    original_urlopen = MODULE.urlopen
    original_url = os.environ.get("MEDIA_OPS_URL")
    MODULE.urlopen = lambda *_args, **_kwargs: Response()
    os.environ["MEDIA_OPS_URL"] = "http://indexer.test"
    try:
        assert MODULE.load_library_index([], ["Example Title"]) == 1
    finally:
        MODULE.urlopen = original_urlopen
        if original_url is None:
            os.environ.pop("MEDIA_OPS_URL", None)
        else:
            os.environ["MEDIA_OPS_URL"] = original_url
        MODULE.reset_library_index()


def test_library_snapshot_explicitly_denied_title_scope_is_rejected() -> None:
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def read() -> bytes:
            return json.dumps({"titleScoped": False, "entries": [{"path": "/library"}]}).encode()

    original_urlopen = MODULE.urlopen
    original_url = os.environ.get("MEDIA_OPS_URL")
    MODULE.urlopen = lambda *_args, **_kwargs: Response()
    os.environ["MEDIA_OPS_URL"] = "http://indexer.test"
    try:
        try:
            MODULE.load_library_index([], ["Example Title"])
        except MODULE.QbtError as exc:
            assert "did not confirm" in str(exc)
        else:
            raise AssertionError("explicitly unscoped response must not be accepted")
    finally:
        MODULE.urlopen = original_urlopen
        if original_url is None:
            os.environ.pop("MEDIA_OPS_URL", None)
        else:
            os.environ["MEDIA_OPS_URL"] = original_url
        MODULE.reset_library_index()


def test_high_korea_eastern_staging():
    name = "High Korea Under the Influence S01E04 1080p HEVC x265-MeGusta"
    source = Path("/incoming/_ws2sort") / (name.replace(" ", ".") + ".mkv")
    rule = MODULE.rule_for(None, {"name": name}, source)
    assert (rule.root, rule.season, rule.episode, rule.total) == (MODULE.EASTERN_STAGING, 1, 4, 7)
    assert "highkoreayakhansaramdeul" in MODULE.library_title_hints([{"name": name}])
    native = "High Korea: 약한 사람들 S01E04 1080p"
    assert MODULE.rule_for(None, {"name": native}, source) == rule
    assert "highkoreaundertheinfluence" in MODULE.library_title_hints([{"name": native}])
    other = native.replace("약한 사람들", "다른 사람들")
    assert "highkoreaundertheinfluence" not in MODULE.library_title_hints([{"name": other}])


def test_final_table_korean_episode_completes_existing_eastern_season():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        eastern_final = root / "_es"
        eastern_staging = root / "_es2sort"
        eastern_final.mkdir()
        eastern_staging.mkdir()
        existing = eastern_staging / "Final Table S01 2026 [-2,4-12of12Ew0]=check=raw"
        existing.mkdir()
        for episode in (*range(1, 3), *range(4, 13)):
            (existing / f"Final Table S01E{episode:02d}.mkv").touch()
        source = existing / "파이널 테이블.E03.261031.720p-NEXT.mp4"
        source.touch()
        name = source.name
        old_final, old_staging = MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING
        MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = eastern_final, eastern_staging
        MODULE.reset_library_index()
        try:
            rule = MODULE.rule_for(None, {"name": name}, source)
            assert rule is not None
            assert (rule.key, rule.kind, rule.root, rule.season, rule.episode, rule.total) == (
                "final_table_2026", "live_action_episode", eastern_staging, 1, 3, 12,
            )
            destination, old, rename_from, existing_episodes, merge_sources = MODULE.destination_for(
                rule, source,
            )
            assert destination == eastern_final / "Final Table, 파이널 테이블 S01 2026 [12Ew0]=check=raw"
            assert old == destination
            assert rename_from == existing
            assert existing_episodes == set((*range(1, 3), *range(4, 13)))
            assert merge_sources == []
        finally:
            MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = old_final, old_staging
            MODULE.reset_library_index()


def test_husband_2026_reconciles_existing_western_staging_season():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old_final, old_eastern_final, old_eastern_staging = (
            MODULE.WESTERN_FINAL, MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING,
        )
        MODULE.WESTERN_FINAL = root / "_ws"
        MODULE.EASTERN_FINAL = root / "_es"
        MODULE.EASTERN_STAGING = root / "_es2sort"
        western_staging = root / "_ws2sort"
        peer = western_staging / "The Husband 2026 S01 [1,3-12of_w0]"
        peer.mkdir(parents=True)
        name = "The Husband 2026 S01E02 1080p DSNP WEB-DL AAC2 0 H 264-playWEB"
        source = peer / (name + "[EZTVx.to].mkv")
        source.touch()
        for episode in (*range(1, 2), *range(3, 13)):
            (peer / f"The.Husband.2026.S01E{episode:02d}.720p.mkv").touch()
        MODULE.reset_library_index()
        try:
            assert "gyeolhonuiwanseong" in MODULE.library_title_hints([{"name": name}])
            rule = MODULE.rule_for(None, {"name": name}, source)
            assert (rule.root, rule.season, rule.episode, rule.total) == (
                MODULE.EASTERN_STAGING, 1, 2, 12,
            )
            other = name.replace("2026", "2023")
            other_rule = MODULE.rule_for(None, {"name": other}, root / other)
            assert other_rule is None or other_rule.root != MODULE.EASTERN_STAGING
            destination, old, rename_from, existing_episodes, merge_sources = MODULE.destination_for(
                rule, source,
            )
            assert destination == MODULE.EASTERN_FINAL / "The Husband, Gyeolhonui Wanseong S01 2026 [12Ew0]"
            assert old == destination
            assert rename_from is None
            assert merge_sources == [peer]
            assert existing_episodes == set(range(1, 13))
        finally:
            MODULE.WESTERN_FINAL, MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = (
                old_final, old_eastern_final, old_eastern_staging,
            )
            MODULE.reset_library_index()


def test_merge_item_resumes_verified_cross_volume_copy():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "source" / "episode.mkv"
        destination = root / "destination" / "episode.mkv"
        source.parent.mkdir()
        destination.parent.mkdir()
        payload = bytes(range(256)) * 4097
        source.write_bytes(payload)
        partial = MODULE.merge_transfer_partial_path(source, destination)
        partial.write_bytes(payload[:123457])
        original_rename = Path.rename

        def cross_device_once(path, target):
            if path == source:
                raise OSError(errno.EXDEV, "simulated cross-volume move")
            return original_rename(path, target)

        with patch.object(Path, "rename", cross_device_once):
            MODULE.move_merge_item(source, destination)
        assert not source.exists()
        assert destination.read_bytes() == payload
        assert not partial.exists()


def test_merge_item_same_volume_rename_ignores_expected_ctime_change():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "source" / "episode.mkv"
        destination = root / "destination" / "episode.mkv"
        source.parent.mkdir()
        destination.parent.mkdir()
        payload = bytes(range(251)) * 257
        source.write_bytes(payload)
        before = source.stat()
        MODULE.move_merge_item(source, destination)
        after = destination.stat()
        assert not source.exists()
        assert destination.read_bytes() == payload
        assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
        )


def test_qbt_merge_verifies_cross_volume_files_before_detaching():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old = root / "_ws2sort" / "The Husband S01 [1,3-12of_w0]"
        old.mkdir(parents=True)
        destination_dir = root / "_es" / "The Husband, Gyeolhonui Wanseong S01 [12Ew0]"
        qbt_source = old / "The.Husband.S01E02.mkv"
        qbt_source.write_bytes(b"qB verified episode")
        other = [qbt_source]
        for episode in (*range(1, 2), *range(3, 13)):
            path = old / f"The.Husband.S01E{episode:02d}.mkv"
            path.write_bytes(f"episode {episode}".encode())
            other.append(path)
        destination = destination_dir / qbt_source.name
        merge_plan = "|".join(
            f"move=>{source}=>{destination_dir / source.name}" for source in other
        )

        class HusbandQbt:
            def __init__(self) -> None:
                self.active = True
                self.path = qbt_source
                self.save_path = old
                self.stale_info = None

            def info(self, torrent_hash=None):
                if not self.active or torrent_hash not in (None, "husband-test"):
                    return []
                if self.stale_info is not None:
                    stale_path, stale_save_path = self.stale_info
                    self.stale_info = None
                    return [{
                        "hash": "husband-test", "name": "The Husband S01E02",
                        "progress": 1, "amount_left": 0,
                        "content_path": str(stale_path), "save_path": str(stale_save_path),
                    }]
                return [{
                    "hash": "husband-test", "name": "The Husband S01E02",
                    "progress": 1, "amount_left": 0,
                    "content_path": str(self.path), "save_path": str(self.save_path),
                }]

            def files(self, _torrent_hash):
                return [{"name": self.path.name, "size": self.path.stat().st_size, "priority": 1}]

            def set_location(self, _torrent_hash, location):
                stale_path, stale_save_path = self.path, self.save_path
                target = location / self.path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                self.path.rename(target)
                self.path = target
                self.save_path = location
                self.stale_info = (stale_path, stale_save_path)

            def delete(self, _torrent_hash, delete_files):
                assert delete_files is False
                self.active = False

        row = {
            "status": "apply", "action": "move_remove_qbt", "hash": "husband-test",
            "qbt_name": "The Husband S01E02", "source": str(qbt_source),
            "source_size": str(qbt_source.stat().st_size),
            "destination_dir": str(destination_dir), "destination": str(destination),
            "rename_from": "", "cleanup_path": "", "cleanup_size": "",
            "cleanup_extras": "[]", "merge_plan": merge_plan,
            "merge_sources": str(old), "batch_members": "[]", "batch_cleanup_dirs": "[]",
        }
        original_rename = Path.rename
        original_sleep = MODULE.time.sleep
        original_move = MODULE.move_merge_item
        failed_once = False

        def cross_device_existing_files(path, target):
            if path.parent == old and path != qbt_source:
                raise OSError(errno.EXDEV, "simulated cross-volume season merge")
            return original_rename(path, target)

        def interrupt_once(source, target, pins=None):
            nonlocal failed_once
            if source == other[2] and not failed_once:
                failed_once = True
                raise OSError("simulated interruption after first verified member")
            return original_move(source, target, pins)

        qbt = HusbandQbt()
        with patch.object(Path, "rename", cross_device_existing_files), \
                patch.object(MODULE, "move_merge_item", interrupt_once), \
                patch.object(MODULE, "MEDIA_MOUNT_PREFLIGHT_ACTIVE", False), \
                patch.object(MODULE.time, "sleep", lambda _seconds: None):
            interrupted = MODULE.apply_rows(qbt, [row])[0]
            assert interrupted["result"] == "error", interrupted
            assert qbt.active and destination.is_file()
            assert not other[1].exists() and (destination_dir / other[1].name).is_file()
            result = MODULE.apply_rows(qbt, [row])[0]
        assert result["result"] == "moved_and_qbt_removed", result
        assert not qbt.active and not old.exists()
        assert all((destination_dir / source.name).is_file() for source in other)

        # An incoming qB file outside the season selects the whole-folder rename path.
        mixed = root / "The Husband S01 [1of_w0]"
        mixed.mkdir()
        first = mixed / "The.Husband.S01E01.mkv"
        first.write_bytes(b"first")
        duplicate = mixed / "The.Husband.S01E01.ToonHub.mkv"
        duplicate.write_bytes(b"planned duplicate")
        foreign = mixed / "Lanterns.S01E04.mkv"
        foreign.write_bytes(b"unrelated")
        final = root / "The Husband S01 [2of_w0]"
        external = HusbandQbt()
        external.path = root / qbt_source.name
        external.path.write_bytes(b"qB verified episode")
        external.save_path = root
        plan = dict(row, source=str(external.path), destination_dir=str(final),
                    destination=str(final / qbt_source.name), rename_from=str(mixed),
                    merge_sources=str(mixed), merge_plan=f"move=>{first}=>{final / first.name}",
                    cleanup_extras=MODULE.cleanup_snapshot([duplicate]))
        with patch.object(MODULE, "MEDIA_MOUNT_PREFLIGHT_ACTIVE", False), \
                patch.object(MODULE.time, "sleep", lambda _seconds: None):
            malformed, blocked = MODULE.apply_rows(external, [dict(plan, merge_plan="broken"), plan])
            assert malformed["result"] == "error", malformed
            assert foreign.is_file() and first.is_file() and duplicate.is_file() and not final.exists(), blocked
            assert external.active and "unplanned" in blocked["detail"], blocked
            foreign.rename(root / foreign.name)
            resumed = MODULE.apply_rows(external, [plan])[0]
            assert resumed["result"] == "moved_and_qbt_removed", resumed
            assert (final / first.name).is_file() and not (final / duplicate.name).exists() and not mixed.exists()


def test_season_rename_preserves_matching_existing_episodes_only() -> None:
    for include_foreign in (False, True):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = root / "_as-new" / (
                "Yi Zhan Cangqiong, GuAn, One Slash to the Heavens S01 "
                "[14-23of26Ew0]=check"
            )
            old.mkdir(parents=True)
            existing = old / "GuAn.S01E16.1080p.VIKI.WEB-DL.mkv"
            existing.write_bytes(b"existing same-season episode")
            if include_foreign:
                foreign = old / "Lanterns.S01E04.1080p.WEB-DL.mkv"
                foreign.write_bytes(b"unrelated series")

            download = root / "downloads"
            download.mkdir()
            source = download / "GuAn.S01E24.1080p.VIKI.WEB-DL.mkv"
            source.write_bytes(b"qB completed episode")
            info = {
                "hash": "guan-test", "name": source.name, "progress": 1,
                "amount_left": 0, "content_path": str(source),
                "save_path": str(download),
            }

            class GuAnQbt:
                active = True
                path = source
                save_path = download

                def info(self, torrent_hash=None):
                    if not self.active or torrent_hash not in (None, "guan-test"):
                        return []
                    return [{**info, "content_path": str(self.path), "save_path": str(self.save_path)}]

                def files(self, _torrent_hash):
                    return [{"name": self.path.name, "size": self.path.stat().st_size, "priority": 1}]

                def set_location(self, _torrent_hash, location):
                    target = Path(location) / self.path.name
                    self.path.rename(target)
                    self.path = target
                    self.save_path = Path(location)

                def delete(self, _torrent_hash, delete_files):
                    assert delete_files is False
                    self.active = False

            final = old.with_name(
                "Yi Zhan Cangqiong, GuAn, One Slash to the Heavens S01 "
                "[14-24of26Ew0]=check"
            )
            row = dict(
                MODULE.row_base(info, source), status="apply", action="move_remove_qbt",
                destination_dir=str(final), destination=str(final / source.name),
                rename_from=str(old),
            )
            rule = MODULE.Rule(
                "guan", "anime_episode", root, "Yi Zhan Cangqiong, GuAn, One Slash to the Heavens",
                ("Yi Zhan Cangqiong", "GuAn", "One Slash to the Heavens"),
                season=1, episode=24, year=2026, total=26,
            )
            assert MODULE.merge_member_matches_rule(existing, rule)
            assert MODULE.episode_key_for_rule(existing, rule) == 16
            qbt = GuAnQbt()
            with patch.object(MODULE, "rule_for", return_value=rule), \
                    patch.object(MODULE, "MEDIA_MOUNT_PREFLIGHT_ACTIVE", False), \
                    patch.object(MODULE.time, "sleep", lambda _seconds: None):
                result = MODULE.apply_rows(qbt, [row])[0]

            if include_foreign:
                assert result["result"] == "error" and "unplanned" in result["detail"], result
                assert qbt.active and source.is_file() and old.is_dir() and not final.exists()
                assert existing.is_file() and foreign.is_file()
            else:
                assert result["result"] == "moved_and_qbt_removed", result
                assert not qbt.active and not source.exists() and not old.exists()
                assert (final / existing.name).read_bytes() == b"existing same-season episode"
                assert (final / source.name).read_bytes() == b"qB completed episode"


def test_unknown_total_anime_batch_stays_staging() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = root / "_as"
        MODULE.ANIME_STAGING = root / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        title = "Example Continuing Anime"
        old = MODULE.ANIME_STAGING / f"{title} S06 2026 [12of_w9]"
        old.mkdir()
        for episode in range(1, 13):
            (old / f"Example.Continuing.Anime.S06E{episode:02d}.mkv").write_bytes(b"existing")
        entries = [
            {"name": f"[Trix] {title} S06E{episode:02d}.mkv", "size": 100, "priority": 1}
            for episode in range(1, 13)
        ]

        class ContinuingAnimeQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        source = MODULE.ANIME_STAGING / "[Trix] Example Continuing Anime S06E01.mkv"
        try:
            rule = MODULE.rule_for(
                ContinuingAnimeQbt(),
                {"hash": "continuing-anime", "name": f"[Trix] {title} S06E01-12 [Batch]"},
                source,
            )
            assert rule is not None and rule.kind == "anime_batch", rule
            assert rule.total is None, rule
            assert rule.root == MODULE.ANIME_STAGING, rule
            target, _, rename_from, _episodes, merge_sources = MODULE.destination_for(rule, source)
            assert target == old and target.parent == MODULE.ANIME_STAGING, target
            assert rename_from is None and merge_sources == [], (rename_from, merge_sources)
            assert "[12of_w9]" in target.name, target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging


def test_miraculous_megusta_is_animation_in_western_staging():
    title = "Miraculous Tales Of Ladybug and Cat Noir S06E21 1080p HEVC x265-MeGusta"
    source = Path("Downloads/_ws2sort") / (title.replace(" ", ".") + "[EZTVx.to].mkv")
    rule = MODULE.rule_for(None, {"name": title}, source)
    assert rule.kind == "anime_episode" and rule.root == MODULE.ANIME_STAGING, rule
    assert (rule.season, rule.episode) == (6, 21)
    alias = source.with_name("Miraculous.Tales.Of.Ladybug.Cat.Noir.S06E24.Queen.of.the.Dreadzone.mkv")
    assert MODULE.merge_member_matches_rule(alias, rule)
    assert not MODULE.merge_member_matches_rule(Path(alias.name.replace("S06", "S05")), rule)
    assert MODULE.rule_for(None, {"name": alias.stem}, alias).key == rule.key
    other = source.with_name(source.name.replace("E21", "E23"))
    mismatch = MODULE.rule_for(None, {"name": title}, other)
    assert not mismatch or mismatch.key != rule.key


def test_miraculous_s06_mixed_orders_keep_separate_stories():
    title = "Miraculous Tales Of Ladybug and Cat Noir S06E16 720p HEVC x265-MeGusta"
    source = Path("Downloads/_ws2sort") / (title.replace(" ", ".") + ".mkv")
    rule = MODULE.rule_for(None, {"name": title}, source)
    folder = MODULE.ANIME_STAGING / (rule.display + " S06 [1-1,3-4,6-7,9-14,17,20-26of26Ew0]=check")
    def matches(root, *args, **kwargs):
        return [folder] if root == folder.parent else []
    with patch.object(MODULE, "matching_dirs", side_effect=matches), patch.object(
        MODULE, "episode_set", return_value={1, 16, 23}
    ), patch.object(MODULE, "library_video_count", return_value=26):
        result = MODULE.destination_for(rule, source)
        assert result == (folder, folder, None, {1, 16, 23}, []), result
        assert MODULE.destination_for(rule, source, additional_episodes={15, 18}) == result
    assert not MODULE.same_story_release(source, folder / "Miraculous.S06E16.Vampigami-TBK.mkv")
    assert MODULE.same_story_release(source, source.with_name(source.name.replace("720p", "1080p")))
    stale = dict(MODULE.row_base({"hash": "a"*40, "name": title}, source),
                 status="apply", action="delete_qbt_duplicate", delete_files="true")
    client = Mock()
    with patch.object(MODULE, "review_holds", return_value={}):
        result = MODULE.apply_rows(client, [stale])[0]
    assert "story" in result["detail"], result
    client.delete.assert_not_called()


def test_short_cartoon_title_finds_existing_western_staging():
    title = "Kiff S02E01 Kiff Has to Sneeze 1080p HULU WEB-DL"
    hints = MODULE.library_title_hints([{"name": title}, {"name": "AOTU WORLD REBORN S01E07"}])
    assert "kiffs02" in hints, hints
    root = MODULE.WESTERN_FINAL.parent / "_ws2sort"
    old = root / "Kiff S02 [1,3,5,7-8,11-12,15-32,41-43,45-48,50-54of_w0]"
    target = root / "Kiff S02 [1-1,3,5,7-8,11-38,41-54of_w0]"
    old_episodes = {1, 3, 5, 7, 8, 11, 12, *range(15, 33), *range(41, 44), *range(45, 49), *range(50, 55)}
    new_episodes = {14, *range(33, 39), 44, 49}
    rows = [
        {"path": str(old), "is_dir": 1},
        {"path": str(target), "is_dir": 1},
    ]
    episodes_by_path = {old: old_episodes, target: new_episodes}
    source = MODULE.ANIME_STAGING / "Kiff.S02E13.New.Episode.1080p.HULU.WEB-DL.mkv"
    rule = MODULE.rule_for(None, {"name": title.replace("E01", "E13")}, source)
    assert MODULE.merge_member_matches_rule(
        old / "Kiff.S02E53.Souvenir.Money.720p.HEVC.x265-MeGusta.mkv", rule,
    )
    assert not MODULE.merge_member_matches_rule(old / "Lanterns.S01E04.mkv", rule)

    def children(path):
        return rows if path == root else []

    def videos(path):
        return [
            {"path": str(path / f"Kiff.S02E{episode:02d}.mkv")}
            for episode in sorted(episodes_by_path.get(path, old_episodes))
        ]

    def indexed_episodes(path, *_args, **_kwargs):
        return set(episodes_by_path.get(Path(path), old_episodes))

    def matching(root_path, *_args, **_kwargs):
        return []

    with patch.object(MODULE, "matching_dirs", side_effect=matching), patch.object(
        MODULE, "indexed_children", side_effect=children,
    ), patch.object(MODULE, "indexed_videos", side_effect=videos), patch.object(
        MODULE, "episode_set", side_effect=indexed_episodes,
    ), patch.object(
        MODULE, "filesystem_child_directories",
        side_effect=lambda path: tuple(
            Path(entry["path"]) for entry in MODULE.indexed_children(path) if entry.get("is_dir")
        ),
    ):
        destination, _, _, _, _ = MODULE.destination_for(rule, source)
        assert destination == target, destination
        _, primary, rename_from, episodes, merge_sources = MODULE.destination_for(rule, source)
        assert primary == target and rename_from is None
        assert episodes == old_episodes | new_episodes
        assert merge_sources == [old]

        second_root = root.parent / "_w2sort"
        second_peer = second_root / old.name
        second_row = {"path": str(second_peer), "is_dir": 1}
        with patch.object(
            MODULE, "indexed_children",
            side_effect=lambda path: rows if path == root else [second_row] if path == second_root else [],
        ):
            try:
                MODULE.destination_for(rule, source)
            except ValueError as exc:
                assert "multiple library roots" in str(exc)
                assert str(old) in str(exc) and str(second_peer) in str(exc)
            else:
                raise AssertionError("ambiguous legacy cartoon folders must not be routed")

        s01 = root / "Kiff S01 [1of_w0]"
        with patch.object(MODULE, "indexed_children", side_effect=lambda path: [
            {"path": str(s01), "is_dir": 1},
        ] if path == root else []), patch.object(
            MODULE, "indexed_videos", return_value=[{"path": str(s01 / "Kiff.S01E01.mkv")}],
        ):
            destination, _, _, _, _ = MODULE.destination_for(rule, source)
            assert destination.parent == MODULE.ANIME_STAGING

        anime_peer = MODULE.ANIME_STAGING / "Kiff S02 [1,3,5of_w0]"
        with patch.object(
            MODULE, "matching_dirs",
            side_effect=lambda path, *_args, **_kwargs: [anime_peer] if path == MODULE.ANIME_STAGING else [],
        ):
            try:
                MODULE.destination_for(rule, source)
            except ValueError as exc:
                assert "multiple library roots" in str(exc)
            else:
                raise AssertionError("split anime/Western staging folders must not be routed")


def test_gakkatsu_ordinal_batch_joins_existing_season_two() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        anime_final = root / "_as"
        anime_staging = root / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        old_roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        season_one = anime_staging / "Gakkatsu! S01 2012 [2of12Ew0]"
        season_two = anime_staging / "Gakkatsu! S02 2013 [2of25Ew0]"
        season_one.mkdir()
        season_two.mkdir()
        for season, folder in ((1, season_one), (2, season_two)):
            for episode in (1, 2):
                path = folder / f"Gakkatsu!.S{season:02d}E{episode:02d}.mkv"
                path.write_bytes(f"s{season}e{episode}".encode())

        entries = []
        for episode in range(3, 26):
            revision = "v3" if episode == 3 else ""
            name = (
                f"[Silent-Raws] Gakkatsu! 2nd Season - {episode:02d}{revision} "
                "(NHK-E 1280x720 x264 AAC).mp4"
            )
            path = season_two / name
            path.write_bytes(f"s02e{episode}".encode())
            entries.append({"name": name, "size": path.stat().st_size, "priority": 1})

        info = {
            "hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "name": "[Silent-Raws] Gakkatsu! 2nd Season (NHK-E 1280x720 x264 AAC)",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(season_two),
            "content_path": str(season_two),
            "size": sum(int(entry["size"]) for entry in entries),
        }

        class GakkatsuQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        source = season_two / str(entries[0]["name"])
        try:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
            rule = MODULE.rule_for(GakkatsuQbt(), info, source)
            assert rule and (rule.season, rule.episode, rule.total) == (2, 3, 25), rule
            with patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                    patch.object(MODULE, "verify_media_integrity", MODULE.sha256_file), \
                    patch.object(MODULE, "english_subtitle_status", return_value=True):
                rows = MODULE.build_plan(
                    GakkatsuQbt(),
                    infos_override=[info],
                    managed_paths_by_hash_override={},
                    source_by_hash_override={info["hash"]: source},
                    library_index_ready=True,
                )
            assert len(rows) == 1, rows
            row = rows[0]
            target = Path(row["destination_dir"])
            assert row["status"] == "apply", row
            assert target == anime_final / "Gakkatsu! S02 2013 [25Ew0]", row
            assert row["rename_from"] == str(season_two), row
            members = json.loads(row["batch_members"])
            assert len(members) == 23 and {member["episode"] for member in members} == set(range(3, 26)), members
        finally:
            MODULE.reset_library_index()
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots


def test_kiff_stale_index_uses_existing_unindexed_season_directory():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        previous_roots = MODULE.WESTERN_FINAL, MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        previous_preflight = MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE
        MODULE.WESTERN_FINAL = root / "_ws"
        MODULE.ANIME_FINAL = root / "_as"
        MODULE.ANIME_STAGING = root / "_as-new"
        MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE = True
        western_staging = root / "_ws2sort"
        old = western_staging / "Kiff S02 [1,3,5,7-8,11-12,15-32,41-43,45-48,50-54of_w0]"
        target = western_staging / "Kiff S02 [1-1,3,5,7-8,11-38,41-54of_w0]"
        old.mkdir(parents=True)
        target.mkdir()
        old_episodes = {1, 3, 5, 7, 8, 11, 12, *range(15, 33), *range(41, 44), *range(45, 49), *range(50, 55)}
        new_episodes = {14, *range(33, 39), 44, 49}
        for episode in old_episodes:
            name = f"Kiff.S02E{episode:02d}.mkv"
            if episode == 53:
                name = "Kiff.S02E53.Souvenir.Money.720p.HEVC.x265-MeGusta.mkv"
            (old / name).write_bytes(b"old")
        for episode in new_episodes:
            (target / f"Kiff.S02E{episode:02d}.mkv").write_bytes(b"new")

        source = MODULE.ANIME_STAGING / "Kiff.S02E13.New.Episode.1080p.HULU.WEB-DL.mkv"
        rule = MODULE.rule_for(None, {"name": "Kiff S02E13 New Episode 1080p HULU WEB-DL"}, source)
        assert rule is not None
        try:
            with patch.object(MODULE, "indexed_children", side_effect=lambda path: [
                {"path": str(old), "is_dir": 1},
            ] if path == western_staging else []):
                destination, primary, rename_from, episodes, merge_sources = MODULE.destination_for(rule, source)
            assert destination == target, destination
            assert primary == target and rename_from is None
            assert episodes == old_episodes | new_episodes
            assert merge_sources == [old]
        finally:
            MODULE.WESTERN_FINAL, MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = previous_roots
            MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE = previous_preflight
            MODULE.reset_library_index()


def test_occupied_season_target_requires_exact_merge_plan():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        target = root / "Kiff S02 [1-1,3,5,7-8,11-38,41-54of_w0]"
        assert MODULE.should_rename_season_directory(target, "")
        target.mkdir()
        assert not MODULE.should_rename_season_directory(target, "move=>old.mkv=>new.mkv")
        try:
            MODULE.should_rename_season_directory(target, "")
        except ValueError as exc:
            assert "without an exact file merge plan" in str(exc)
        else:
            raise AssertionError("occupied season target must not be overwritten or merged implicitly")


def test_traffic_cops_does_not_alias_cops():
    original_western_final = MODULE.WESTERN_FINAL
    try:
        with tempfile.TemporaryDirectory() as temp:
            library = Path(temp) / "library"
            MODULE.WESTERN_FINAL = library / "_ws"
            staging = library / "_ws2sort"
            traffic_folder = staging / "All New Traffic Cops, Traffic Cops S13 2025 [-2,4,27-30,35of_w0]"
            cops_folder = staging / "Cops S13 [7-7,14,20of_w0]"
            traffic_folder.mkdir(parents=True)
            cops_folder.mkdir()
            for episode in (1, 2, 4, 26, 27, 28, 29, 30, 35):
                (traffic_folder / f"All.New.Traffic.Cops.S13E{episode:02}.mkv").write_bytes(b"episode")

            traffic_title = "All New Traffic Cops S13E22 1080p HDTV H264-DARKFLiX"
            traffic_path = staging / "All.New.Traffic.Cops.S13E22.1080p.HDTV.H264-DARKFLiX.mkv"
            traffic_rule = MODULE.rule_for(None, {"name": traffic_title}, traffic_path)
            assert traffic_rule is not None, traffic_rule
            assert traffic_rule.display == "All New Traffic Cops", traffic_rule
            assert (traffic_rule.season, traffic_rule.episode) == (13, 22), traffic_rule
            assert traffic_rule.root == staging, traffic_rule
            destination, _, rename_from, _, _ = MODULE.destination_for(traffic_rule, traffic_path)
            expected = staging / "All New Traffic Cops, Traffic Cops S13 2025 [-2,4,22,26-30,35of_w0]"
            assert destination == expected, (destination, expected, traffic_rule)
            assert rename_from == traffic_folder, (rename_from, traffic_folder)

            cops_title = "Cops S13E22 720p HEVC x265-MeGusta"
            cops_path = staging / "Cops.S13E22.720p.HEVC.x265-MeGusta.mkv"
            cops_rule = MODULE.rule_for(None, {"name": cops_title}, cops_path)
            assert cops_rule is not None and cops_rule.display == "Cops", cops_rule
            assert (cops_rule.season, cops_rule.episode) == (13, 22), cops_rule
    finally:
        MODULE.WESTERN_FINAL = original_western_final
        MODULE.existing_season_folders.cache_clear()
        MODULE.reset_library_index()


def test_library_title_hints_include_known_aliases() -> None:
    info = {
        "hash": "chiramune-test",
        "name": "Chiramune S01E23 1080p WEB-DL",
        "content_path": "/downloads/Chiramune.S01E23.mkv",
    }
    hints = set(MODULE.library_title_hints([info]))
    assert {
        "chiramune",
        "chitosekunwaramunebinnonaka",
        "chitoseisintheramunebottle",
    } <= hints, hints


def test_other_way_accented_scope_and_exact_season() -> None:
    title = "90 Day Fiance The Other Way"
    hints = MODULE.library_title_hints([{"name": title + " S08E13 1080p HEVC x265-MeGusta"}])
    assert "90dayfianctheotherway" in hints and "90dayfiancetheotherway" in hints, hints
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        expected = root / "90 Day Fiancé: The Other Way S08 2026 [10of_w0]=check"
        expected.mkdir()
        (root / "90 Day Fiancé S08 [13Ew0]").mkdir()
        (root / "90 Day Fiancé: The Other Way S07 [13Ew0]").mkdir()
        assert MODULE.matching_dirs(root, (title,), 8) == [expected]


def test_s01_alias_matches_legacy_seasonless_folder() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        legacy = root / "The Fable 2024 [25EwX]"
        legacy.mkdir()
        assert MODULE.matching_dirs(root, ("The Fable S01",), 1) == [legacy]
        assert not MODULE.matching_dirs(root, ("The Fable S02",), 2)


def test_library_title_hints_drop_per_episode_release_noise() -> None:
    infos = [
        {
            "hash": "episode-1",
            "name": "[ASW] Example Show - S01E01 [1080p HEVC x265]",
            "content_path": "/downloads/Example.Show.S01E01.mkv",
        },
        {
            "hash": "episode-2",
            "name": "[SubsPlease] Example Show - S01E02 (480p)",
            "content_path": "/downloads/Example.Show.S01E02.mkv",
        },
    ]
    hints = MODULE.library_title_hints(infos)
    assert hints == ["exampleshow"], hints


def test_stream_small_episodes_first_and_skip_only_whole_attempted_groups() -> None:
    def info(digit, name, size):
        return dict(hash=digit * 40, name=name, size=size, progress=1, amount_left=0,
                    content_path="/downloads/" + name)

    pack = info("a", "Batch Show S01 Complete", 90)
    film = info("b", "Medium Film 2020.mkv", 200)
    small = info("c", "Example Show S01E01.mkv", 100)
    large = info("d", "Example Show S01E02.mkv", 600)
    infos = [pack, film, small, large]
    assert MODULE.completed_qbt_title_groups(infos) == [[small, large], [film], [pack]]
    calls = []

    def plan(_client, infos_override, managed_paths_by_hash_override, **kwargs):
        assert set(managed_paths_by_hash_override) == {item["hash"] for item in infos}
        calls.append(infos_override)
        return []

    with patch.dict(os.environ, {"QBT_SORT_ATTEMPTED": film["hash"] + "," + small["hash"]}), \
            patch.object(MODULE, "write_rows"), patch.object(MODULE, "load_library_index") as lookup, \
            patch.object(MODULE, "qbt_paths_by_hash", return_value={}), \
            patch.object(MODULE, "source_for", return_value=None), patch.object(MODULE, "build_plan", plan):
        MODULE.build_plan_stream(object(), infos)
        assert calls == [[small, large], [pack]]
        assert film not in lookup.call_args.args[0]


def test_stream_plan_batches_index_fetch_and_persists_each_title_group() -> None:
    infos = [
        {"hash": "show-e01", "name": "Example Show S01E01", "size": 20, "progress": 1, "amount_left": 0,
         "content_path": "/downloads/Example.Show.S01E01.mkv"},
        {"hash": "show-e02", "name": "Example Show S01E02", "size": 10, "progress": 1, "amount_left": 0,
         "content_path": "/downloads/Example.Show.S01E02.mkv"},
        {"hash": "small-film", "name": "Small Film 2020", "size": 5, "progress": 1, "amount_left": 0,
         "content_path": "/downloads/Small.Film.2020.mkv"},
        {"hash": "unfinished", "name": "Unrelated Unfinished S01E01", "size": 50, "progress": 0.25, "amount_left": 40,
         "content_path": "/downloads/Unrelated.Unfinished.S01E01.mkv"},
    ]

    class FakeClient:
        def __init__(self) -> None:
            self.reset_calls = 0

        def reset_file_cache(self) -> None:
            self.reset_calls += 1

    client = FakeClient()
    saved_snapshots: list[list[dict[str, str]]] = []
    index_calls: list[list[str]] = []
    plan_calls: list[list[str]] = []
    events: list[list[dict[str, str]]] = []
    stage_events: list[str] = []
    output = io.StringIO()
    saved = {
        "write_rows": MODULE.write_rows,
        "load_library_index": MODULE.load_library_index,
        "qbt_paths_by_hash": MODULE.qbt_paths_by_hash,
        "build_plan": MODULE.build_plan,
        "source_for": MODULE.source_for,
    }

    def fake_write_rows(_path, rows) -> None:
        saved_snapshots.append([dict(row) for row in rows])

    def fake_load_library_index(_infos, hints) -> int:
        stage_events.append("index")
        index_calls.append(list(hints))
        return 1

    def fake_qbt_paths_by_hash(group, _client):
        stage_events.append("files:" + ",".join(item["hash"] for item in group))
        return {item["hash"]: [Path(item["content_path"])] for item in group}

    def fake_build_plan(_client, infos_override=None, **kwargs):
        assert kwargs["library_index_ready"] is True
        assert kwargs["reset_file_cache"] is False
        current = list(infos_override or [])
        assert set(kwargs["source_by_hash_override"]) == {item["hash"] for item in current}
        plan_calls.append([item["hash"] for item in current])
        return [{"hash": item["hash"], "status": "apply", "qbt_name": item["name"]} for item in current]

    def fake_source(_client, info):
        stage_events.append("source:" + info["hash"])
        return Path(str(info["content_path"]))

    MODULE.write_rows = fake_write_rows
    MODULE.load_library_index = fake_load_library_index
    MODULE.qbt_paths_by_hash = fake_qbt_paths_by_hash
    MODULE.build_plan = fake_build_plan
    MODULE.source_for = fake_source
    try:
        from contextlib import redirect_stdout
        with redirect_stdout(output):
            rows = MODULE.build_plan_stream(client, infos)
        events = [
            json.loads(line.split("\t", 1)[1])
            for line in output.getvalue().splitlines()
            if line.startswith("MEDIAOPS_PLAN_GROUP\t")
        ]
    finally:
        for name, value in saved.items():
            setattr(MODULE, name, value)

    if client.reset_calls != 1:
        raise AssertionError(f"qB file cache reset {client.reset_calls} times, want once")
    if len(index_calls) != 1:
        raise AssertionError(f"ClickHouse title snapshot fetched {len(index_calls)} times, want once")
    if any("unrelatedunfinished" in hint for hint in index_calls[0]):
        raise AssertionError(f"incomplete qB entries inflated title lookup hints: {index_calls[0]!r}")
    if stage_events[:3] != ["index", "files:small-film", "source:small-film"]:
        raise AssertionError(f"first title waited for unrelated qB file lists: {stage_events!r}")
    if len(plan_calls) != 2 or len(events) != 2:
        raise AssertionError(f"planned {len(plan_calls)} groups and emitted {len(events)} events, want 2 each")
    if plan_calls[0] != ["small-film"] or set(plan_calls[1]) != {"show-e01", "show-e02"}:
        raise AssertionError(f"groups were not size-ordered with same-title episodes together: {plan_calls}")
    if [len(snapshot) for snapshot in saved_snapshots] != [0, 1, 3]:
        raise AssertionError(f"persisted snapshots were not cumulative before each event: {[len(x) for x in saved_snapshots]}")
    if [len(group) for group in events] != [1, 2] or len(rows) != 3:
        raise AssertionError(f"unexpected streamed plan rows: events={events!r} rows={rows!r}")


def test_stream_plan_holds_one_title_failure_and_continues(fail_lookup=False) -> None:
    infos = [
        {"hash": "broken", "name": "Broken Show S01E01", "size": 10, "progress": 1, "amount_left": 0,
         "content_path": "/downloads/Broken.Show.S01E01.mkv"},
        {"hash": "good", "name": "Good Show S01E01", "size": 20, "progress": 1, "amount_left": 0,
         "content_path": "/downloads/Good.Show.S01E01.mkv"},
    ]

    class FakeClient:
        def reset_file_cache(self) -> None:
            pass

    import contextlib
    original = {
        "write_rows": MODULE.write_rows,
        "load_library_index": MODULE.load_library_index,
        "qbt_paths_by_hash": MODULE.qbt_paths_by_hash,
        "build_plan": MODULE.build_plan,
        "source_for": MODULE.source_for,
    }
    def fake_build_plan(_client, infos_override=None, **_kwargs):
        current = list(infos_override or [])
        if current[0]["hash"] == "broken":
            raise ValueError("fixture title failure")
        return [{"hash": item["hash"], "status": "apply", "qbt_name": item["name"]} for item in current]

    def lookup(group, _client):
        if fail_lookup and group[0]["hash"] == "broken":
            raise OSError("fixture title failure at manifest lookup")
        return {item["hash"]: [Path(item["content_path"])] for item in group}

    MODULE.write_rows = lambda _path, _rows: None
    MODULE.load_library_index = lambda _infos, _hints: 1
    MODULE.qbt_paths_by_hash = lookup
    MODULE.build_plan = fake_build_plan
    MODULE.source_for = lambda _client, info: Path(str(info["content_path"]))
    try:
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            rows = MODULE.build_plan_stream(FakeClient(), infos)
        groups = [
            json.loads(line.split("\t", 1)[1])
            for line in captured.getvalue().splitlines()
            if line.startswith("MEDIAOPS_PLAN_GROUP\t")
        ]
    finally:
        for name, value in original.items():
            setattr(MODULE, name, value)
    if [row["hash"] for row in rows] != ["broken", "good"]:
        raise AssertionError(f"title failure stopped planning later groups: {rows!r}")
    if groups[0][0]["status"] != "review" or "fixture title failure" not in groups[0][0]["reason"]:
        raise AssertionError(f"failed title was not isolated as review: {groups[0]!r}")
    if groups[1][0]["hash"] != "good" or groups[1][0]["status"] != "apply":
        raise AssertionError(f"later title was not planned: {groups[1]!r}")


def test_remove_empty_qbt_source_directory_is_non_recursive_and_scoped() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        guarded = root / "guarded"
        guarded.mkdir()
        with patch.object(MODULE, "preflight_media_paths"), patch.object(MODULE, "QbtClient") as client, \
                patch.object(MODULE, "qbt_media_paths", return_value=[root]), \
                patch.object(MODULE, "PinnedPaths") as guard, patch.object(sys, "stderr", io.StringIO()):
            client.return_value.info.return_value = []
            pins = guard.return_value.__enter__.return_value
            pins.resolve.return_value = guarded
            pins.recheck.side_effect = RuntimeError("mount changed during qB query")
            assert MODULE.main(["sort", "remove-empty-dir", str(guarded)]) == 1
            assert guarded.is_dir()
            guard.assert_called_once_with([guarded], write=True)
            pins.recheck.side_effect = None
            with patch.object(sys, "stdout", io.StringIO()):
                assert MODULE.main(["sort", "remove-empty-dir", str(guarded)]) == 0
            pins.resolve.assert_called_with(guarded)
            assert not guarded.exists()
            title = root / "_wSequels" / "The Kissing Booth 2018 [w0]"
            wrapper = title / "The Kissing Booth 2018 720p WEB-HD 750 MB - iExTV"
            wrapper.mkdir(parents=True)
            pins.resolve.return_value = wrapper
            with patch.object(MODULE, "WESTERN_SEQUELS_ROOT", title.parent), \
                    patch.object(MODULE, "qbt_media_paths", return_value=[]), \
                    patch.object(sys, "stdout", io.StringIO()):
                args = ["sort", "remove-empty-dir", str(wrapper)]
                assert MODULE.main(args) == 1  # no matching movie
                movie = title / (wrapper.name + ".mp4")
                movie.write_bytes(b"movie")
                client.return_value.info.return_value = [{"content_path": str(title)}]
                assert MODULE.main(args) == 1
                client.return_value.info.return_value = []
                (wrapper / "art.jpg").touch()
                assert MODULE.main(args) == 1
                (wrapper / "art.jpg").unlink()
                assert MODULE.main(args) == 0
                assert not wrapper.exists() and movie.read_bytes() == b"movie"
        empty = root / "empty-source"
        empty.mkdir()
        assert MODULE.remove_empty_source_directory(empty, [], [root]) is True
        assert not empty.exists()

        occupied = root / "occupied-source"
        occupied.mkdir()
        keep = occupied / "keep.mkv"
        keep.write_bytes(b"keep")
        try:
            MODULE.remove_empty_source_directory(occupied, [], [root])
        except OSError:
            pass
        else:
            raise AssertionError("non-empty directory was removed")
        assert keep.read_bytes() == b"keep"

        managed = root / "qbt-managed"
        managed.mkdir()
        try:
            MODULE.remove_empty_source_directory(managed, [managed / "episode.mkv"], [root])
        except ValueError:
            pass
        else:
            raise AssertionError("qB-managed directory was removed")
        assert managed.is_dir()

        qbt_root = root / "qbt-root"
        qbt_root.mkdir()
        sibling = qbt_root / "empty-sibling"
        sibling.mkdir()
        content_path = qbt_root / "other" / "active.mkv"
        paths = MODULE.qbt_content_paths([{
            "save_path": str(qbt_root),
            "content_path": str(content_path),
        }])
        assert paths == [content_path]
        assert MODULE.remove_empty_source_directory(sibling, paths, [qbt_root]) is True
        assert not sibling.exists()

        parent_owned = qbt_root / "empty-child"
        parent_owned.mkdir()
        root_paths = MODULE.qbt_content_paths([{
            "save_path": str(qbt_root),
            "content_path": str(qbt_root),
        }])
        assert root_paths == [qbt_root]
        assert MODULE.remove_empty_source_directory(parent_owned, root_paths, [qbt_root]) is True
        assert not parent_owned.exists()

        outside = root.parent / f"{root.name}-outside"
        outside.mkdir()
        try:
            MODULE.remove_empty_source_directory(outside, [], [root])
        except ValueError:
            pass
        else:
            raise AssertionError("directory outside the allowed root was removed")
        assert outside.is_dir()
        outside.rmdir()


def test_partial_move_samples_exclude_renames_and_preallocation() -> None:
    with tempfile.TemporaryDirectory() as root:
        target = Path(root) / "episode.mkv"
        meter = MODULE.MoveMeter([(target, 1000)])
        output = io.StringIO()
        with patch.object(sys, "stdout", output):
            target.write_bytes(bytes(1000))
            meter.sample(target, 1000, target.stat(), 1.0)
            target.write_bytes(bytes(100))
            meter.sample(target, 1000, target.stat(), 2.0)
            assert not output.getvalue()
            target.write_bytes(bytes(500))
            meter.sample(target, 1000, target.stat(), 4.0)
            assert output.getvalue() == "QB MOVE PROGRESS bytes=400 elapsed_ms=2000\n"
            target.write_bytes(bytes(1000))
            meter.sample(target, 1000, target.stat(), 5.0)
            assert len(output.getvalue().splitlines()) == 1
        with patch.object(MODULE, "PinnedPaths") as pins, patch.object(sys, "stdout", io.StringIO()) as out:
            pins.return_value.__enter__.return_value.resolve.side_effect = lambda path: path
            meter = MODULE.MoveMeter([(Path(root) / "missing.mkv", 1000), (target, 1000)])
            with patch.object(MODULE.time, "monotonic", side_effect=[2.0, 4.0]):
                target.write_bytes(bytes(100))
                meter.poll(Path(root))
                target.write_bytes(bytes(500))
                meter.poll(Path(root))
            assert out.getvalue() == "QB MOVE PROGRESS bytes=400 elapsed_ms=2000\n"


def test_preferred_episode_in_stale_marker_folder():
    assert MODULE.parse_compact_episode("[ASW] PSYREN - 10 [1080p]", ("PSYREN",)) == 10
    assert MODULE.parse_compact_episode("[ASW] PSYREN - 10 [1080p]", ("PSYREN",), 2) is None
    assert MODULE.parse_compact_episode("[ASW] PSYREN II - 10 [1080p]", ("PSYREN",)) is None
    assert MODULE.parse_compact_episode("[ASW] PSYREN - Omake - 10 [1080p]", ("PSYREN",)) is None
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "_as-new"
        season = root / "PSYREN S01 2026 [9of_w0]"
        season.mkdir(parents=True)
        for number in range(1, 10):
            (season / f"[ASW] PSYREN - {number:02d} [1080p HEVC].mkv").write_bytes(b"earlier")
        keeper = season / "[SubsPlease] PSYREN - 10 (480p) [6FC732E4].mkv"
        keeper.write_bytes(b"keep")
        source = root / "PSYREN.S01E10.1080p.CR.WEB-DL.JPN.AAC2.0.H.264.MSubs-ToonsHub.mkv"
        source.write_bytes(b"larger copy")
        info = dict(hash="a"*40, name=source.name, progress=1, amount_left=0,
                    content_path=str(source), save_path=str(root), size=source.stat().st_size)

        class Client:
            def info(self, *_):
                return [info]

            def files(self, *_):
                return [dict(name=source.name, size=info["size"], priority=1)]

        MODULE.reset_library_index()
        with patch.multiple(MODULE, ANIME_STAGING=root, ANIME_FINAL=Path(temp)/"_as",
                            library_context_roots=lambda _: ((root, "anime"),),
                            load_library_index=lambda *_: 0, manual_alias_rows=lambda: [],
                            verify_media_integrity=MODULE.sha256_file,
                            english_subtitle_status=lambda *_a, **_kw: True):
            row, = MODULE.build_plan(Client())
            assert row["action"] == "delete_qbt_duplicate", (row["reason"], row["action"])
            assert row["cleanup_path"] == str(keeper)
            assert not row["merge_plan"] and not row["rename_from"]

            # A larger second preferred release must not relocate the season either.
            source = source.rename(root / "[ASW] PSYREN - 10 [1080p HEVC][3D96E96D].mkv")
            info.update(name=source.name, content_path=str(source))
            MODULE.reset_library_index()
            row, = MODULE.build_plan(Client())
            assert row["action"] == "delete_qbt_duplicate", row["reason"]
            assert row["cleanup_path"] == str(keeper)
            assert row["merge_count"] == "0" and not row["merge_sources"]
            assert not row["merge_plan"] and not row["rename_from"]
            assert row["destination"] == str(keeper)


def test_suspicious_zip_requires_rss_provenance():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "Episode-MeGusta[EZTVx.to].zip"
        with path.open("wb") as fixture:
            fixture.truncate(118557093)
        digest = "a" * 40
        info = dict(hash=digest, content_path=str(path), save_path=tmp, size=118557093,
                    progress=1, amount_left=0, state="stalledUP", name="Episode")

        class Client:
            removed = False

            def info(self):
                return [] if self.removed else [info]

            def files(self, key):
                assert key == digest
                return [dict(name=path.name, size=info["size"])]

            def delete(self, key, delete_files):
                assert key == digest and delete_files
                self.removed = True
                path.unlink()

        client = Client()
        def plan():
            return MODULE.build_plan(client, source_by_hash_override={digest: None},
                                     managed_paths_by_hash_override={}, library_index_ready=True)
        assert "suspicious" in plan()[0]["reason"]
        info["tags"] = "rss-auto"
        rows = plan()
        assert rows[0]["action"] == "delete_rss_installer"
        info["tags"] = "not-rss-auto"
        assert MODULE.apply_rows(client, rows)[0]["result"] == "error"
        assert path.exists()
        info["tags"] = "rss-auto"
        results = MODULE.apply_rows(client, rows)
        assert client.removed and MODULE.verify_rows(client, rows, results) == 0


def test_selected_plan_skips_only_unrelated_incomplete_temp_manifests():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        temp = root / "dlTemp"
        selected = dict(hash="1" * 40, name="Kiff S02E13", progress=1, amount_left=0,
                        content_path=str(root / "library" / "Kiff S02E13.mkv"))
        pending = dict(hash="2" * 40, progress=0.3, amount_left=10,
                       content_path=str(temp / "Other"))
        local = dict(pending, hash="3" * 40, content_path=str(root / "library" / "Season"))
        calls = []

        class Client:
            def info(self):
                return [pending]

            def files(self, digest):
                calls.append(digest)
                return [dict(name="E01.mkv", priority=1)]

        client = Client()
        with patch.object(MODULE, "QBT_TEMP_ROOT", temp), \
                patch.object(MODULE, "source_for", return_value=None), \
                patch.object(MODULE, "load_library_index"):
            for source, skipped in [(selected, True), (dict(selected, content_path=str(temp / "Show")), False)]:
                calls.clear()
                MODULE.build_plan(client, [source, pending, local], plan_hashes=selected["hash"])
                assert local["hash"] in calls
                assert (pending["hash"] not in calls) == skipped, calls
            calls.clear()
            MODULE.current_qbt_paths(client)
            assert calls == [pending["hash"]]


def test_pending_sibling_in_temp_keeps_existing_season():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        season = root / "Lockdown Zone Level X S01 [7-12of_w0]"
        season.mkdir()
        source = season / "Lockdown Zone - Level X - S01E02 - Reunion.mkv"
        source.write_bytes(b"episode")
        for ep in range(7, 13):
            (season / f"Lockdown.Zone.Level.X.S01E{ep:02}.mkv").touch()
        digest = "a" * 40
        finished = dict(hash=digest, name=source.name, save_path=str(season),
                        content_path=str(source), progress=1, amount_left=0)
        sibling = dict(hash="b" * 40, save_path=str(season), progress=0.4,
                       content_path=str(root / "dlTemp" / "S01E01.mkv"))
        rule = MODULE.Rule("generic_anime_episode", "anime_episode", root,
                           "Lockdown Zone Level X", ("Lockdown Zone Level X",), 1, 2)
        with patch.object(MODULE, "ANIME_STAGING", root), \
                patch.object(MODULE, "ANIME_FINAL", root / "completed"), \
                patch.object(MODULE, "rule_for", return_value=rule), \
                patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                patch.object(MODULE, "qbt_video_entries", return_value=[{}]), \
                patch.object(MODULE, "matching_dirs", side_effect=lambda path, *a, **kw: [season] if path == root else []), \
                patch.dict(os.environ, {"QBT_DEFER_MARKER_DIRS": "[]"}):
            row, = MODULE.build_plan(object(), [finished, sibling], {}, {digest: source},
                                     library_index_ready=True, plan_hashes=digest)
            assert row["status"] == "apply" and row["destination"] == str(source), row
            assert not row["rename_from"] and not row["merge_sources"]
            stale, = MODULE.build_plan(object(), [finished], {}, {digest: source},
                                       library_index_ready=True, plan_hashes=digest)
            assert stale["rename_from"] == str(season)

            class Client:
                def info(self, *args, **kwargs):
                    return [finished, sibling]

            with patch.object(MODULE, "qbt_info_by_hash", return_value=finished), \
                    patch.object(MODULE, "source_for", side_effect=AssertionError("stale plan accepted")):
                for key in ("rename_from", "merge_sources"):
                    changed = dict(stale, rename_from="", merge_sources="")
                    changed[key] = str(season)
                    result, = MODULE.apply_rows(Client(), [changed])
                    assert "pending qB destination" in result["detail"], result


def test_direct_episode_without_cleanup_does_not_expand_other_manifests():
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "Example S01E01.mkv"
        source.write_bytes(b"episode")
        info = dict(hash="a" * 40, name=source.name, progress=1, amount_left=0,
                    save_path=tmp, content_path=str(source))
        row = dict(MODULE.row_base(info, source), status="apply", action="move_remove_qbt",
                   destination=str(source), destination_dir=tmp)
        with patch.object(MODULE, "qbt_info_by_hash", return_value=info), \
                patch.object(MODULE, "source_for", return_value=source), \
                patch.object(MODULE, "qbt_has_hash", return_value=False), \
                patch.object(MODULE, "current_qbt_paths", return_value=[]) as owners, \
                patch.object(MODULE.time, "sleep"):
            client = Mock(spec=MODULE.QbtClient)
            result, = MODULE.apply_rows(client, [row])
            assert result["result"] == "moved_and_qbt_removed", result
            client.delete.assert_called_once_with(info["hash"], False)
            assert owners.call_count == 0, owners.call_count
            assert source.read_bytes() == b"episode"


def test_inspect_hash_shows_partial_members():
    output = io.StringIO()
    with patch.object(MODULE, "QbtClient") as client, patch.object(MODULE, "source_for", return_value=None), \
            redirect_stdout(output):
        client.return_value.info.return_value = [{"hash": "a"*40, "progress": 0.999}]
        client.return_value.files.return_value = [
            dict(name="01.mkv", size=200, priority=1, progress=1, availability=2),
            dict(name="02.mkv", size=200, priority=1, progress=0.998, availability=0),
            dict(name="03.mkv", size=200, priority=0),
        ]
        assert MODULE.main(["sorter", "inspect-hash", "a"*40]) == 0
        files = json.loads(output.getvalue())["files"]
        assert [(f["progress"], f["availability"]) for f in files] == [(1, 2), (0.998, 0), (None, None)]


def test_ko_beast_exact_ova():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        info = {"name": "KO Seiki Beast Sanjuushi (KO Century Beast Warriors) (K.O. Beast)"}
        members = [{"name": f"KO Seiki Beast Sanjuushi/KO_Century_Beast_{n:02d}[10bit][SSP-Corp].mkv"}
                   for n in range(1, 8)]
        source = root / members[1]["name"]
        with patch.object(MODULE, "ANIME_STAGING", root), patch.object(MODULE, "ANIME_FINAL", root / "final"), \
                patch.object(MODULE, "matching_dirs", return_value=[]), \
                patch.object(MODULE, "qbt_video_entries", return_value=members) as files:
            rule = MODULE.rule_for(object(), info, source)
            assert rule and rule.episodes == tuple(range(1, 8)), rule
            assert MODULE.destination_for(rule, source)[0] == root / "final" / (
                "K.O. Beast, KO Seiki Beast Sanjuushi, KO Century Beast Warriors OVA S01 1992 [7Ew0]"
            )
            for bad in (members[:-1], members[:-1] + members[:1], members + [{"name": "Other.mkv"}]):
                files.return_value = bad
                assert MODULE.rule_for(object(), info, source) is None


def test_hyakko_complete_batch_routes_episodes_and_keeps_ova_as_extra():
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final = base / "_as"
        staging = base / "_as-new"
        final.mkdir()
        staging.mkdir()
        wrapper = staging / "[project-gxs] Hyakko [10bit 720p]"
        wrapper.mkdir()
        entries = []
        for episode in range(1, 14):
            name = f"[project-gxs] Hyakko - {episode:02d} [10bit 720p] [{episode:08X}].mkv"
            path = wrapper / name
            path.write_bytes(f"episode {episode}".encode())
            entries.append({
                "name": f"{wrapper.name}/{name}", "size": path.stat().st_size,
                "priority": 1, "progress": 1,
            })
        ova_name = "[project-gxs] Hyakko - OVA [10bit DVD 480p] [6C5A8CAF].mkv"
        ova = wrapper / ova_name
        ova.write_bytes(b"OVA")
        entries.append({
            "name": f"{wrapper.name}/{ova_name}", "size": ova.stat().st_size,
            "priority": 1, "progress": 1,
        })

        digest = "d" * 40
        info = {
            "hash": digest, "name": "[project-gxs] Hyakko [10bit 720p]",
            "state": "stoppedUP", "progress": 1, "amount_left": 0,
            "save_path": str(staging), "content_path": str(wrapper),
            "size": sum(int(entry["size"]) for entry in entries),
        }

        class HyakkoQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        old_roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        old_episode_set_cache = MODULE._EPISODE_SET_CACHE
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final, staging
        MODULE._EPISODE_SET_CACHE = {}
        try:
            with patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                    patch.object(MODULE, "qbt_episode_duplicate_losers", return_value={}):
                planned = MODULE.build_plan(
                    HyakkoQbt(), infos_override=[info], managed_paths_by_hash_override={},
                    source_by_hash_override={digest: wrapper / Path(entries[0]["name"]).name},
                    library_index_ready=True, plan_hashes=digest,
                )
            assert len(planned) == 1 and planned[0]["status"] == "apply", planned
            row = planned[0]
            target = final / "Hyakko S01 [13Ew0]"
            assert row["action"] == "move_remove_qbt" and Path(row["destination_dir"]) == target, row
            members = json.loads(row["batch_members"])
            assert len(members) == 14, members
            assert {item["episode"] for item in members if item["episode"] is not None} == set(range(1, 14))
            assert [item for item in members if item["episode"] is None] == [members[-1]], members
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots
            MODULE._EPISODE_SET_CACHE = old_episode_set_cache


def test_future_gpx_complete_nested_batch_routes_and_flattens():
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final = base / "_as"
        staging = base / "_as-new"
        old = final / "Future GPX Cyber Formula S01 1991, Shinseiki GPX Cyber Formula [37Ew0]"
        wrapper = old / "Future GPX Cyber Formula TV [480p,12.2GB] (1991)"
        wrapper.mkdir(parents=True)
        final.mkdir(exist_ok=True)
        staging.mkdir()
        entries = []
        for episode in range(1, 38):
            checksum = f"{episode:08X}"
            name = f"[Exiled-Destiny] Future GPX Cyber Formula Ep{episode:02d} ({checksum}).mkv"
            path = wrapper / name
            path.write_bytes(f"episode {episode}".encode())
            entries.append({
                "name": f"{wrapper.name}/{name}", "size": path.stat().st_size,
                "priority": 1, "progress": 1,
            })

        digest = "c" * 40
        title = "Future GPX Cyber Formula [480p DVD] unofficial batch"
        info = {
            "hash": digest, "name": title, "state": "stoppedUP", "progress": 1,
            "amount_left": 0, "save_path": str(old), "content_path": str(wrapper),
            "size": sum(int(entry["size"]) for entry in entries),
        }

        class FutureGPXQbt:
            def __init__(self) -> None:
                self.removed = False
                self.set_location_calls = 0

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, digest):
                    return []
                return [dict(info)]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                self.set_location_calls += 1
                location.mkdir(parents=True, exist_ok=True)
                wrapper.rename(location / wrapper.name)
                info["save_path"] = str(location)
                info["content_path"] = str(location / wrapper.name)

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        qbt = FutureGPXQbt()
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        old_results, old_preflight = MODULE.RESULTS, MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE
        old_episode_set_cache = MODULE._EPISODE_SET_CACHE
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final, staging
        MODULE.RESULTS = base / "sort-results.tsv"
        MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE = False
        MODULE._EPISODE_SET_CACHE = {}
        try:
            source = wrapper / Path(entries[0]["name"]).name
            rule = MODULE.rule_for(qbt, info, source)
            assert rule and rule.kind == "anime_batch" and rule.total == 37, rule
            with patch.object(MODULE, "manual_alias_rows", return_value=[]), \
                    patch.object(MODULE, "qbt_episode_duplicate_losers", return_value={}):
                planned = MODULE.build_plan(
                    qbt, infos_override=[info], managed_paths_by_hash_override={},
                    source_by_hash_override={digest: source}, library_index_ready=True,
                    plan_hashes=digest,
                )
            assert len(planned) == 1 and planned[0]["status"] == "apply", planned
            row = planned[0]
            assert row["action"] == "move_remove_qbt", row
            target = Path(row["destination_dir"])
            assert target == final / (
                "Future GPX Cyber Formula, Shinseiki GPX Cyber Formula S01 1991 [37Ew0]"
            ), target
            members = json.loads(row["batch_members"])
            assert len(members) == 37 and all("flat_destination" in item for item in members), members

            class FixturePins:
                def __init__(self, _paths, write=False) -> None:
                    self.write = write

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                @staticmethod
                def resolve(path):
                    return Path(path)

                @staticmethod
                def recheck():
                    return None

            with patch.object(MODULE, "PinnedPaths", FixturePins):
                applied = MODULE.apply_rows(qbt, planned)
                assert MODULE.verify_rows(qbt, planned, applied) == 0
            assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]
            assert qbt.removed and qbt.set_location_calls == 1
            assert not old.exists(), f"old release wrapper remains: {old}"
            assert len(list(target.glob("*.mkv"))) == 37
            assert all(path.is_file() for path in target.iterdir())
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging
            MODULE.RESULTS, MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE = old_results, old_preflight
            MODULE._EPISODE_SET_CACHE = old_episode_set_cache


def test_stale_index_filters_before_remote_metadata() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        title = "Wagamama High Spec"
        season = root / f"{title} S01 2016 [4of12Ew0]"
        season.mkdir()
        (root / f"{title} S01").touch()
        nested = root / "Nested Series" / "Season 02"
        nested.mkdir(parents=True)
        unrelated = {root / f"Other {n}" for n in range(100)}
        for path in unrelated:
            path.mkdir()
        probes = []
        stat = Path.stat

        def observe(path, *args, **kwargs):
            if path in unrelated:
                probes.append(path)
            return stat(path, *args, **kwargs)

        MODULE.existing_season_folders.cache_clear()
        with patch.object(MODULE, "_LIBRARY_INDEX", {}), patch.object(
            MODULE, "indexed_path_is_fresh", return_value=False
        ), patch.object(Path, "stat", observe), patch.object(
            MODULE, "library_context_roots", return_value=((root, "anime"),)
        ):
            assert MODULE.matching_dirs(root, (title,), 1) == [season]
            name = f"[HorribleSubs] {title} - 10 [720p].mkv"
            rule = MODULE.existing_library_episode_rule({}, season / name, name)
            assert rule and rule.season == 1 and rule.episode == 10, rule
            name = "Nested Series S02E10.mkv"
            rule = MODULE.existing_library_episode_rule({}, nested / name, name)
            assert rule and rule.season == 2, rule
            assert not probes, len(probes)
            records = MODULE.existing_season_folders(((str(root), "anime", 1),))
            assert {record[4] for record in records} == {str(season), str(nested)}


def test_stale_indexed_season_alias_cannot_be_selected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "_as-new"
        root.mkdir()
        title = "Akame ga Kill! Theater, Akame ga Kill! Gekijou, AkaKill! Theater"
        existing = root / f"{title} S01 2014 [2-2,4-8of24Ew0]"
        missing = root / f"{title} S01 2014 [1-1,3,10-19,21-24of24Ew0]"
        existing.mkdir()
        video = existing / "[DeadFish] Akame ga Kill! Theater - 02 - ONA [480p][AAC].mp4"
        video.write_bytes(b"existing episode")
        rows = [
            {
                "path": str(root), "dir": str(root.parent), "base": root.name,
                "ext": "", "root": str(root), "rootKind": "staging",
                "is_dir": 1, "size": 0, "modifiedAt": 0,
            },
            {
                "path": str(existing), "dir": str(root), "base": existing.name,
                "ext": "", "root": str(root), "rootKind": "staging",
                "is_dir": 1, "size": 0, "modifiedAt": 0,
            },
            {
                "path": str(missing), "dir": str(root), "base": missing.name,
                "ext": "", "root": str(root), "rootKind": "staging",
                "is_dir": 1, "size": 0, "modifiedAt": 0,
            },
            {
                "path": str(video), "dir": str(existing), "base": video.name,
                "ext": video.suffix, "root": str(root), "rootKind": "staging",
                "is_dir": 0, "size": video.stat().st_size, "modifiedAt": 0,
            },
            {
                "path": str(missing / "[Vivid-Asenshi] Akame ga Kill Theater - 01.mkv"),
                "dir": str(missing), "base": "[Vivid-Asenshi] Akame ga Kill Theater - 01.mkv",
                "ext": ".mkv", "root": str(root), "rootKind": "staging",
                "is_dir": 0, "size": 100, "modifiedAt": 0,
            },
        ]
        MODULE.install_library_index(rows)
        MODULE.existing_season_folders.cache_clear()
        try:
            with patch.object(MODULE, "indexed_path_is_fresh", return_value=True):
                aliases = (title, "Akame ga Kill Theater")
                assert MODULE.matching_dirs(root, aliases, 1) == [existing]
                records = MODULE.existing_season_folders(
                    ((str(root), "anime", 1),), frozenset(MODULE.title_keys(title)),
                )
                assert {record[4] for record in records} == {str(existing)}
        finally:
            MODULE.existing_season_folders.cache_clear()
            MODULE.reset_library_index()


def test_akame_ona_episode_files_are_included_in_season_marker() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        staging = base / "_as-new"
        final = base / "_as"
        staging.mkdir()
        final.mkdir()
        title = "Akame ga Kill! Theater, Akame ga Kill! Gekijou, AkaKill! Theater"
        existing = staging / f"{title} S01 2014 [2-2,4-8of24Ew0]"
        existing.mkdir()
        files = [
            *(f"[DeadFish] Akame ga Kill! Theater - {episode:02d} - ONA [480p][AAC].mp4"
              for episode in (2, 4, 5, 6, 7, 8)),
            *(f"[Vivid-Asenshi] Akame ga Kill Theater - {episode:02d} [{episode:08X}].mkv"
              for episode in (1, 3, *range(10, 20), *range(21, 25))),
        ]
        for name in files:
            (existing / name).write_bytes(b"video")
        old_roots = (MODULE.ANIME_FINAL, MODULE.ANIME_STAGING)
        try:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final, staging
            MODULE.reset_library_index()
            source = existing / "[Vivid-Asenshi] Akame ga Kill Theater - 01 [00000001].mkv"
            rule = MODULE.Rule(
                "akame_ga_kill_theater", "anime_episode", staging, title,
                ("Akame ga Kill Theater", "Akame ga Kill! Gekijou", "AkaKill! Theater"),
                season=1, episode=1, year=2014, total=24,
            )
            target, _, rename_from, episodes, _ = MODULE.destination_for(rule, source)
            expected = set(range(1, 9)) | set(range(10, 20)) | set(range(21, 25))
            assert episodes == expected, (sorted(episodes), sorted(expected))
            assert rename_from == existing, rename_from
            assert target == staging / f"{title} S01 2014 [-8,10-19,21-24of24Ew0]", target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots
            MODULE.reset_library_index()


def test_narumi_shorts_share_bilingual_season_not_main_series() -> None:
    source = "Kaiju.No.8.Original.Short.Anime.Narumis.Week.at.Work.S01E01.1080p.BILI.WEB-DL.JPN.AAC2.0.H.265.MSubs-ToonsHub.mkv"
    japanese = "Kaijuu 8-gou - Narumi no Heijitsu"
    english = "Narumi's Week at Work"
    label = f"{japanese}, {english}"
    hints = MODULE.library_title_hints([{"name": source}])
    assert MODULE.norm(japanese) in hints, hints
    for title in (MODULE.display_title(source), japanese, english, label):
        display, aliases = MODULE.known_anime_aliases(title)
        assert display == label and japanese in aliases, (title, display)
    assert MODULE.known_anime_aliases("Kaijuu 8-gou")[0] != label
    assert MODULE.known_anime_aliases("Kaiju No. 8: Hoshina's Day Off")[0] != label
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        season = root / f"{japanese} S01 [4Ew0]"
        season.mkdir()
        (root / "Kaijuu 8-gou S01 [12Ew0]").mkdir()
        assert MODULE.matching_dirs(root, aliases, 1) == [season]


def test_odebu_aliases_merge_english_and_japanese_season_folders() -> None:
    english = "The Final-Boss Prince Is Somehow Obsessed with the Chubby Villainess Reincarnated Me"
    japanese = "Odebu Akujo ni Tensei Shitara"
    canonical = f"{english}, {japanese}"
    for query in (
        english,
        english.replace(" ", ".") + " S01E01.1080p.WEB-DL",
        japanese,
        f"{japanese}, {english}",
    ):
        display, aliases = MODULE.known_anime_aliases(query)
        assert display == canonical, (query, display)
        assert english in aliases and japanese in aliases, (query, aliases)
    short_release = "[Judas] Odebu - S01E01.mkv"
    short_display, short_aliases = MODULE.known_anime_aliases(MODULE.display_title(short_release))
    assert short_display == canonical, (short_release, short_display)
    assert english in short_aliases and japanese in short_aliases, (short_release, short_aliases)

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        staging = root / "_as-new"
        final = root / "_as"
        staging.mkdir()
        final.mkdir()
        english_dir = staging / f"{english} S01 [1of_w0]"
        japanese_dir = staging / f"{japanese} S01 [1of_w0]"
        english_dir.mkdir()
        japanese_dir.mkdir()
        (english_dir / "The.Final-Boss.Prince.S01E01.mkv").write_bytes(b"english alias")
        (japanese_dir / "[SubsPlease] Odebu Akujo ni Tensei Shitara - 01.mkv").write_bytes(b"japanese alias")

        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final, staging
        MODULE.existing_season_folders.cache_clear()
        try:
            matches = MODULE.matching_dirs(staging, aliases, 1)
            assert set(matches) == {english_dir, japanese_dir}, matches
            source = staging / (
                f"[ASW] {english} S01E02.mkv"
            )
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None and rule.display == canonical, rule
            target, _, rename_from, _, merge_sources = MODULE.destination_for(rule, source)
            assert target == staging / f"{canonical} S01 [2of_w0]", target
            assert rename_from in {english_dir, japanese_dir}, rename_from
            assert merge_sources == [japanese_dir if rename_from == english_dir else english_dir], merge_sources

            short_source = staging / short_release
            short_rule = MODULE.rule_for(None, {"name": short_release}, short_source)
            assert short_rule is not None and short_rule.display == canonical, short_rule
            short_target, _, short_rename_from, _, short_merge_sources = MODULE.destination_for(
                short_rule, short_source,
            )
            assert short_target == staging / f"{canonical} S01 [1of_w0]", short_target
            assert short_rename_from in {english_dir, japanese_dir}, short_rename_from
            assert short_merge_sources == [
                japanese_dir if short_rename_from == english_dir else english_dir
            ], short_merge_sources
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging
            MODULE.existing_season_folders.cache_clear()


def test_dual_audio_beats_jpn_only_duplicate() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        dual = root / "Welsh.and.Shedar.S01E10.1080p.NF.WEB-DL.DUAL.AAC2.0.H.264.mkv"
        jpn = root / "Welsh.and.Shedar.S01E10.1080p.AMZN.WEB-DL.JPN.DDP2.0.H.264.mkv"
        dual.write_bytes(bytes(90))
        jpn.write_bytes(bytes(50))
        assert MODULE.choose_episode_keeper(
            "ToonHub", dual.stat().st_size, [jpn], dual.name, source_path=dual,
        ) == ("source", None, [jpn])
        assert MODULE.choose_episode_keeper(
            "ToonHub", jpn.stat().st_size, [dual], jpn.name, source_path=jpn,
        ) == ("existing", dual, [])


def test_interrupted_merge_excludes_reviewed_cleanup_duplicate() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old_root = root / "old-season"
        destination = root / "new-season"
        old_root.mkdir()
        destination.mkdir()
        duplicate = old_root / "Welsh.and.Shedar.S01E10.JPN.mkv"
        retained_source = old_root / "Welsh.and.Shedar.S01E11.mkv"
        duplicate.write_bytes(b"reviewed smaller duplicate")
        retained_source.write_bytes(b"retained episode")
        cleanup = MODULE.cleanup_snapshot([duplicate])
        merge_plan = "|".join((
            f"move=>{duplicate}=>{destination / duplicate.name}",
            f"move=>{retained_source}=>{destination / retained_source.name}",
        ))
        before_apply = MODULE.rebase_merge_cleanup_snapshot(
            cleanup, [old_root], destination, allow_missing=True,
        )
        assert MODULE.exclude_merge_cleanup_items(merge_plan, before_apply) == (
            f"move=>{retained_source}=>{destination / retained_source.name}"
        )

        (destination / retained_source.name).write_bytes(retained_source.read_bytes())
        retained_source.unlink()
        duplicate.unlink()
        old_root.rmdir()
        after_interruption = MODULE.rebase_merge_cleanup_snapshot(
            cleanup, [old_root], destination, allow_missing=True,
        )
        cleanup_path = Path(MODULE.cleanup_entries(after_interruption)[0]["path"])
        assert cleanup_path == destination / duplicate.name
        assert not cleanup_path.exists()
        filtered = MODULE.exclude_merge_cleanup_items(merge_plan, after_interruption)
        assert filtered == f"move=>{retained_source}=>{destination / retained_source.name}"
        assert MODULE.merge_plan_is_complete({"merge_plan": filtered})


def test_single_episode_markers_use_explicit_range() -> None:
    assert MODULE.format_episode_marker({1}) == "[1of_w0]"
    assert MODULE.format_episode_marker({1}, total=12) == "[1of12Ew0]"
    assert MODULE.format_episode_marker({12}, total=12) == "[12-12of12Ew0]"
    assert MODULE.format_episode_marker({1}, total=1) == "[1Ew0]"


def test_ozmafia_mixed_selected_batch_completes_existing_season() -> None:
    assert MODULE.display_title(
        "[Ohys-Raws] Ozmafia!! (MX 1280x720 x264 AAC)"
    ) == "Ozmafia!!"
    assert MODULE.parse_compact_episode(
        "[Ohys-Raws] Ozmafia!! - 12 END (MX 1280x720 x264 AAC).mp4",
        ("Ozmafia!!",), 1,
    ) == 12
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final = base / "_as"
        anime_staging = base / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        season = anime_staging / "Ozmafia!! S01 2016 [3of12Ew0]"
        season.mkdir()
        for episode in range(1, 4):
            (season / f"[DeadFish] Ozmafia!! - {episode:02d} [720p][AAC].mp4").write_bytes(
                bytes([episode]) * 32
            )
        for episode in range(4, 13):
            suffix = " END" if episode == 12 else ""
            name = f"[Ohys-Raws] Ozmafia!! - {episode:02d}{suffix} (MX 1280x720 x264 AAC).mp4"
            (season / name).write_bytes(bytes([episode]) * 64)

        torrent_hash = "7b4bab75575b6ed51d929e56b9e262ab24675d06"
        partfile = season / f".{torrent_hash}.parts"
        partfile.write_bytes(b"qB partial pieces")
        entries = []
        for episode in range(1, 13):
            suffix = " END" if episode == 12 else ""
            name = f"[Ohys-Raws] Ozmafia!! - {episode:02d}{suffix} (MX 1280x720 x264 AAC).mp4"
            entries.append({
                "name": name,
                "size": (season / name).stat().st_size if episode >= 4 else 50 + episode,
                "priority": 1 if episode >= 4 else 0,
            })
        info = {
            "hash": torrent_hash,
            "name": "[Ohys-Raws] Ozmafia!! (MX 1280x720 x264 AAC)",
            "progress": 1,
            "amount_left": 0,
            "state": "stoppedUP",
            "save_path": str(season),
            "content_path": str(season),
            "size": sum(int(entry["size"]) for entry in entries if entry["priority"] > 0),
        }

        class OzmafiaQbt:
            def __init__(self) -> None:
                self.detached = False

            def info(self, _torrent_hash: str | None = None) -> list[dict[str, object]]:
                return [] if self.detached else [info]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

            def set_location(self, _torrent_hash: str, destination: Path) -> None:
                destination.mkdir(parents=True, exist_ok=True)
                for entry in entries:
                    if entry["priority"] <= 0:
                        continue
                    source_path = season / str(entry["name"])
                    target_path = destination / str(entry["name"])
                    source_path.rename(target_path)
                info["save_path"] = str(destination)
                info["content_path"] = str(destination)

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.detached = True

        old_roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        old_rule_for = MODULE.rule_for
        old_duplicate_scan = MODULE.qbt_episode_duplicate_losers
        old_alias_rows = MODULE.manual_alias_rows
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        rule = MODULE.Rule(
            "ozmafia_s01", "anime_episode", anime_staging,
            "Ozmafia!!", ("Ozmafia!!",), 1, 8, year=2016, total=12,
        )
        MODULE.rule_for = lambda _client, _info, _source: rule
        MODULE.qbt_episode_duplicate_losers = lambda *_args, **_kwargs: {}
        MODULE.manual_alias_rows = lambda: []
        try:
            source = season / str(entries[7]["name"])
            rows = MODULE.build_plan(
                OzmafiaQbt(),
                infos_override=[info],
                managed_paths_by_hash_override={},
                source_by_hash_override={torrent_hash: source},
                library_index_ready=True,
            )
            assert len(rows) == 1
            row = rows[0]
            assert row["status"] == "apply", row["reason"]
            assert row["action"] == "merge_qbt_batch", row["action"]
            assert Path(row["destination_dir"]) == anime_final / "Ozmafia!! S01 2016 [12Ew0]"
            keepers = json.loads(row["batch_keeper_plan"])
            assert [int(item["episode"]) for item in keepers] == list(range(1, 13)), keepers
            assert [item["origin"] for item in keepers[:3]] == ["existing"] * 3, keepers[:3]
            assert [item["origin"] for item in keepers[3:]] == ["qbt"] * 9, keepers[3:]
            assert MODULE.cleanup_entries(row["cleanup_extras"]) == [
                {
                    "path": str(partfile),
                    "size": partfile.stat().st_size,
                    "sha256": MODULE.sha256_file(partfile),
                }
            ]
            unexpected = season / "unclassified.nfo"
            unexpected.write_text("keep and require review", encoding="utf-8")
            held = MODULE.build_plan(
                OzmafiaQbt(),
                infos_override=[info],
                managed_paths_by_hash_override={},
                source_by_hash_override={torrent_hash: source},
                library_index_ready=True,
            )
            assert len(held) == 1 and held[0]["status"] == "review", held
            unexpected.unlink()

            client = OzmafiaQbt()
            receipts = MODULE.apply_qbt_batch_mixed(client, row, info)
            assert client.detached is True
            assert len(receipts) == 12
            assert {int(item["episode"]) for item in receipts} == set(range(1, 13))
            assert not season.exists(), season
            target = Path(row["destination_dir"])
            assert len([path for path in target.iterdir() if path.suffix.lower() == ".mp4"]) == 12
            assert not (target / partfile.name).exists()
            result = {
                "hash": torrent_hash,
                "result": "merged_qbt_batch_and_qbt_removed",
                "member_receipts": json.dumps(receipts, separators=(",", ":")),
            }
            assert MODULE.verify_rows(client, [row], [result]) == 0
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots
            MODULE.rule_for = old_rule_for
            MODULE.qbt_episode_duplicate_losers = old_duplicate_scan
            MODULE.manual_alias_rows = old_alias_rows


def test_ameiro_batch_uses_existing_season_context() -> None:
    release = "[Fumei] Ame-iro Cocoa in Hawaii (CR 1080p)"
    assert MODULE.display_title(release) == "Ame-iro Cocoa in Hawaii"
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final = base / "_as"
        anime_staging = base / "_as-new"
        eastern_final = base / "_es"
        eastern_staging = base / "_es2sort"
        western_final = base / "_ws"
        for root in (anime_final, anime_staging, eastern_final, eastern_staging, western_final):
            root.mkdir()
        season = anime_staging / "Ame-iro Cocoa in Hawaii, Rainy Cocoa in Hawaii S03 2016 [2of12Ew0]"
        season.mkdir()
        for episode in (1, 2):
            path = season / f"[DeadFish] Ame-iro Cocoa in Hawaii - {episode:02d} [720p][AAC].mp4"
            path.write_bytes(bytes([episode]) * 32)
        entries = []
        for episode in range(3, 13):
            name = f"[Fumei] Ame-iro Cocoa in Hawaii - {episode:02d} (CR 1080p).mp4"
            path = season / name
            path.write_bytes(bytes([episode]) * 64)
            entries.append({"name": name, "size": path.stat().st_size, "priority": 1})
        info = {
            "hash": "a" * 40,
            "name": release,
            "progress": 1,
            "amount_left": 0,
            "save_path": str(anime_staging),
            "content_path": str(season),
            "size": sum(int(entry["size"]) for entry in entries),
        }

        class AmeiroQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        old_roots = (
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING,
            MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING, MODULE.WESTERN_FINAL,
        )
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = eastern_final, eastern_staging
        MODULE.WESTERN_FINAL = western_final
        MODULE.reset_library_index()
        try:
            source = season / str(entries[0]["name"])
            rule = MODULE.rule_for(AmeiroQbt(), info, source)
            assert rule is not None, "Ame-iro qB batch was not routed"
            assert rule.season == 3 and rule.episode == 3 and rule.total == 12, rule
            assert rule.root == anime_staging, rule
            assert MODULE.episode_key_for_rule(Path(str(entries[0]["name"])), rule) == 3
            target, _, rename_from, existing, _ = MODULE.destination_for(
                rule, source, additional_episodes=set(range(3, 13)),
            )
            assert rename_from == season, rename_from
            assert existing == set(range(1, 13)), existing
            assert target == anime_final / "Ame-iro Cocoa in Hawaii, Rainy Cocoa in Hawaii S03 2016 [12Ew0]", target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots[:2]
            MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = old_roots[2:4]
            MODULE.WESTERN_FINAL = old_roots[4]
            MODULE.reset_library_index()


def main() -> None:
    focused_case = os.environ.get("MEDIA_SORT_TEST_CASE", "").strip()
    if focused_case == "index-receipt-inspect":
        test_inspect_index_receipts_reports_pending_receipt_details()
        print("PASS qB sorter pending index receipts are inspectable without replay")
        return
    if focused_case == "index-receipt-supersede":
        test_supersede_index_receipt_is_exact_idempotent_and_never_retried()
        print("PASS superseded qB sorter receipt is terminal and never retried")
        return
    if focused_case == "index-receipt-retry":
        test_sorter_index_receipt_queue_retries_idempotently()
        print("PASS qB sorter index receipts persist, retry and deduplicate")
        return
    if focused_case == "stale-indexed-season":
        test_stale_indexed_season_alias_cannot_be_selected()
        print("PASS stale indexed season aliases are excluded from routing")
        return
    if focused_case == "akame-marker":
        test_akame_ona_episode_files_are_included_in_season_marker()
        print("PASS ONA episode names contribute to the existing season marker")
        return
    if focused_case == "odebu-alias":
        test_odebu_aliases_merge_english_and_japanese_season_folders()
        print("PASS ODEBU English/Japanese aliases converge on one staging season")
        return
    if focused_case == "future-gpx":
        test_future_gpx_complete_nested_batch_routes_and_flattens()
        print("PASS Future GPX complete batch routes and flattens into one canonical season")
        return
    if focused_case == "hyakko-batch":
        test_hyakko_complete_batch_routes_episodes_and_keeps_ova_as_extra()
        print("PASS Hyakko 13-episode batch routes with its OVA uncounted")
        return
    if focused_case == "dual-audio-edition":
        test_dual_audio_beats_jpn_only_duplicate()
        print("PASS explicit dual-audio editions beat JPN-only copies")
        return
    if focused_case == "merge-cleanup-resume":
        test_interrupted_merge_excludes_reviewed_cleanup_duplicate()
        print("PASS interrupted merge resumes after reviewed duplicate cleanup")
        return
    if focused_case == "ozmafia-mixed-batch":
        test_ozmafia_mixed_selected_batch_completes_existing_season()
        print("PASS Ozmafia selected qB batch preserves existing episodes and routes complete season")
        return
    if focused_case == "ameiro-season-context":
        test_ameiro_batch_uses_existing_season_context()
        print("PASS Ame-iro batch uses existing S03 context and completed-season destination")
        return
    if focused_case == "gakkatsu-ordinal":
        test_gakkatsu_ordinal_batch_joins_existing_season_two()
        print("PASS Gakkatsu! 2nd Season batch joins existing S02")
        return
    if focused_case == "episode-markers":
        test_single_episode_markers_use_explicit_range()
        print("PASS singleton and contiguous-prefix episode markers")
        return
    test_sorter_index_receipt_queue_retries_idempotently()
    test_inspect_index_receipts_reports_pending_receipt_details()
    test_supersede_index_receipt_is_exact_idempotent_and_never_retried()
    test_gakkatsu_ordinal_batch_joins_existing_season_two()
    test_single_episode_markers_use_explicit_range()
    test_dual_audio_beats_jpn_only_duplicate()
    test_interrupted_merge_excludes_reviewed_cleanup_duplicate()
    test_ozmafia_mixed_selected_batch_completes_existing_season()
    test_narumi_shorts_share_bilingual_season_not_main_series()
    test_odebu_aliases_merge_english_and_japanese_season_folders()
    test_stale_index_filters_before_remote_metadata()
    test_stale_indexed_season_alias_cannot_be_selected()
    test_akame_ona_episode_files_are_included_in_season_marker()
    test_ko_beast_exact_ova()
    test_hyakko_complete_batch_routes_episodes_and_keeps_ova_as_extra()
    test_future_gpx_complete_nested_batch_routes_and_flattens()
    test_batch_owner_paths_resolved_once_per_preview()
    test_batch_preview_hash_is_never_a_playback_receipt()
    test_batch_keeper_digest_reuses_exact_receipt_only()
    test_romelia_first_cour_batches_share_staging_target()
    test_title_named_batch_is_not_its_own_keeper()
    test_inspect_hash_shows_partial_members()
    test_direct_episode_without_cleanup_does_not_expand_other_manifests()
    test_pending_sibling_in_temp_keeps_existing_season()
    release = "[FckDubs] Lockdown Zone: Level X ( Kankin Kuiki Level X ) - 02 - Reunion [1080p h264][DDP2.0]"
    keys = MODULE.title_keys(MODULE.display_title(release))
    for title in ("Lockdown Zone Level X", "Kankin Kuiki Level X"):
        assert MODULE.norm(title) in keys, keys
    assert not keys.intersection(MODULE.title_keys("Lockdown Zone Level X Special"))
    test_selected_plan_skips_only_unrelated_incomplete_temp_manifests()
    test_suspicious_zip_requires_rss_provenance()
    focused_case = os.environ.get("MEDIA_SORT_TEST_CASE", "").strip()
    if focused_case == "pinned-file-identity":
        test_pinned_file_check_accepts_resolved_mount_alias()
        print("PASS pinned-file identity accepts resolved aliases and rejects other files")
        return
    if focused_case == "kanata":
        test_kanata_batch_stays_in_existing_incomplete_season()
        print("PASS Kanata batch remains in the existing 24-episode incomplete season")
        return
    if focused_case == "black-clover":
        test_black_clover_s02_finale_stays_in_existing_final_season()
        print("PASS Black Clover S02 E183 completes and merges into _as")
        return
    if focused_case == "the-husband":
        test_husband_2026_reconciles_existing_western_staging_season()
        test_merge_item_resumes_verified_cross_volume_copy()
        test_qbt_merge_verifies_cross_volume_files_before_detaching()
        print("PASS The Husband S01 reconciles exact legacy staging season into _es")
        return
    if focused_case == "the-fable-alias":
        test_s01_alias_matches_legacy_seasonless_folder()
        print("PASS S01 aliases match legacy seasonless library folders")
        return
    if focused_case == "traffic-cops":
        test_traffic_cops_does_not_alias_cops()
        print("PASS All New Traffic Cops does not match the unrelated Cops series")
        return
    if focused_case == "season-rename":
        test_season_rename_preserves_matching_existing_episodes_only()
        print("PASS season rename preserves matching episodes and rejects foreign files")
        return
    if focused_case == "unknown-batch-staging":
        test_unknown_total_anime_batch_stays_staging()
        print("PASS unknown-total anime batch stays in staging")
        return
    if focused_case == "duplicate-cache-only":
        test_qbt_duplicate_delete_waits_for_async_removal()
        print("PASS duplicate deletion uses cached-only keeper verification")
        return
    if focused_case:
        raise SystemExit(f"unknown MEDIA_SORT_TEST_CASE: {focused_case}")
    test_preferred_episode_in_stale_marker_folder()
    test_high_korea_eastern_staging()
    test_final_table_korean_episode_completes_existing_eastern_season()
    test_husband_2026_reconciles_existing_western_staging_season()
    test_merge_item_resumes_verified_cross_volume_copy()
    test_qbt_merge_verifies_cross_volume_files_before_detaching()
    test_season_rename_preserves_matching_existing_episodes_only()
    test_unknown_total_anime_batch_stays_staging()
    test_miraculous_megusta_is_animation_in_western_staging()
    test_miraculous_s06_mixed_orders_keep_separate_stories()
    test_short_cartoon_title_finds_existing_western_staging()
    test_traffic_cops_does_not_alias_cops()
    label = "AOTU World Reborn, AOTU Shijie Reborn"
    for title in ("AOTU WORLD REBORN", "Aotu Shijie Reborn", label):
        assert MODULE.known_anime_aliases(title)[0] == label
    assert MODULE.known_anime_aliases("AOTU World")[0] != label
    test_partial_move_samples_exclude_renames_and_preallocation()
    test_previous_as_batch_results_through_full_planner()
    test_review_hold_survives_isolated_plans_and_stale_apply()
    test_nested_subtitle_after_partial_merge()
    test_mixed_editions_are_not_merge_losers()
    test_qbt_write_requires_pinned_destination()
    test_selection_refreshes_metadata_and_priorities()
    test_payload_delete_requires_live_mount_and_stable_path()
    test_reviewed_nested_release_extras()
    test_reviewed_directory_merge_extras_are_frozen_and_scoped()
    test_reviewed_directory_extras_apply_and_verify_exact_snapshot()
    test_reviewed_directory_extras_refuse_changed_or_qbt_owned_source()
    test_qbt_move_detaches_before_cleanup_sidecars()
    test_qbt_duplicate_delete_waits_for_async_removal()
    test_western_download_alias_duplicate()
    test_ludwig_untagged_keeper()
    test_ludwig_special_keeps_regular_coverage()
    test_animal_oddballs_untagged_default()
    test_gift_forced_default_is_not_dialogue()
    test_flat_recovery_does_not_promote_a_single_batch_member()
    test_wonder_egg_special_is_not_an_extra_regular_episode()
    test_gift_season_year_not_repeated()
    test_duplicate_plan_never_starts_decode()
    test_jet_lag_moving_sibling_defers_only_same_episode()
    test_grouped_elf_uses_verified_library_instead_of_intermediate_asw()
    test_ace_finale_cross_group()
    test_tantei_alias_duplicate_skips_destination_scan()
    test_dandivine_batch_uses_existing_title()
    test_zombie_batch_alias_uses_existing_staging_season()
    test_dark_summoner_episode_routes_to_existing_season_not_omake_folder()
    test_single_qbt_candidate_skips_duplicate_probes()
    test_qbt_episode_duplicate_losers_preserves_omake_scope_and_uncertain_editions()
    test_complete_short_judas_titles()
    test_revision_limit_uses_smallest_release()
    test_comma_in_western_title_keeps_nested_gap_in_existing_season()
    test_year_tagged_pack_fills_existing_western_gap()
    test_nested_western_gap_uses_audited_total()
    test_exact_plan_keeps_other_owner_paths()
    test_hnime_is_held_from_generic_sorter()
    test_qbt_file_manifest_is_cached_and_invalidated_after_rename_or_delete()
    test_source_subtree_lookup_is_bounded_and_excludes_reserved_paths()
    test_library_snapshot_sends_batched_title_hints_and_requires_scope_ack()
    test_legacy_library_snapshot_without_scope_ack_is_accepted_as_full_snapshot()
    test_library_snapshot_explicitly_denied_title_scope_is_rejected()
    test_library_title_hints_include_known_aliases()
    test_other_way_accented_scope_and_exact_season()
    test_library_title_hints_drop_per_episode_release_noise()
    test_stream_small_episodes_first_and_skip_only_whole_attempted_groups()
    test_stream_plan_batches_index_fetch_and_persists_each_title_group()
    test_stream_plan_holds_one_title_failure_and_continues()
    test_stream_plan_holds_one_title_failure_and_continues(fail_lookup=True)
    test_remove_empty_qbt_source_directory_is_non_recursive_and_scoped()
    with tempfile.TemporaryDirectory() as temp:
        plan = Path(temp) / "sort_finished_qbt_current_plan.tsv"
        rows = [{"hash": "a" * 40, "qbt_name": "Example S01" * 100}]
        MODULE.write_rows(plan, rows)
        assert not plan.exists(), "sorter state must not emit a loose TSV plan"
        assert MODULE.read_rows(plan) == rows
        database = MODULE.sorter_state_db(plan)
        with sqlite3.connect(database) as connection:
            codec, compressed, raw_size, digest = connection.execute(
                "SELECT codec,payload,uncompressed_bytes,sha256 FROM sorter_state WHERE name=?",
                (plan.name,),
            ).fetchone()
        assert codec == "zlib" and len(zlib.decompress(compressed)) == raw_size
        assert digest == hashlib.sha256(zlib.decompress(compressed)).hexdigest()
        results = Path(temp) / "sort_finished_qbt_current_results.tsv"
        result_rows = [
            {"hash": "A" * 40, "result": "failed", "detail": "delete verification failed"},
            {"hash": "b" * 40, "result": "moved", "detail": "verified"},
        ]
        MODULE.write_results(results, result_rows)
        preview = io.StringIO()
        with patch.object(MODULE, "PLAN", plan), patch.object(MODULE, "RESULTS", results), \
                patch.object(sys, "stdout", preview), patch.object(MODULE, "QbtClient", side_effect=AssertionError):
            assert MODULE.main(["sorter", "inspect-plan", "A" * 40]) == 0
            assert json.loads(preview.getvalue()) == rows
            summary_rows = [
                {"hash": "a" * 40, "qbt_name": "Example ready", "action": "move_remove_qbt",
                 "status": "ready", "source": "/source/a.mkv", "source_size": "100",
                 "destination_dir": "/library/Example", "reason": "safe"},
                {"hash": "b" * 40, "qbt_name": "Example review", "action": "review",
                 "status": "review", "source": "/source/b.mkv", "source_size": "200",
                 "destination_dir": "", "reason": "needs evidence"},
            ]
            MODULE.write_rows(plan, summary_rows)
            preview.seek(0)
            preview.truncate(0)
            assert MODULE.main(["sorter", "inspect-plan-summary"]) == 0
            assert json.loads(preview.getvalue()) == {
                "total": 2,
                "counts": {"move_remove_qbt/ready": 1, "review/review": 1},
                "rows": summary_rows,
            }
        assert MODULE.result_rows_for_hash(results, "a" * 40) == [result_rows[0]]
        assert MODULE.result_rows_for_hash(results, "c" * 40) == []
        failed_rows = [
            {"hash": "d" * 40, "result": "error", "detail": "cleanup target changed"},
            {"hash": "e" * 40, "result": "moved_and_qbt_removed", "detail": "verified"},
            {"hash": "f" * 40, "result": "failed", "detail": "verification failed"},
        ]
        MODULE.write_results(results, failed_rows)
        assert MODULE.failed_result_rows(results) == [failed_rows[0], failed_rows[2]]

    with tempfile.TemporaryDirectory() as indexed_tmp:
        indexed_root = Path(indexed_tmp) / "_as"
        indexed_root.mkdir()
        indexed_folder = indexed_root / "Indexed Show S01 [2of_w0]"
        indexed_folder.mkdir()
        first = indexed_folder / "Indexed.Show.S01E01.mkv"
        second = indexed_folder / "Indexed.Show.S01E02.mkv"
        first.write_bytes(b"1" * 100)
        second.write_bytes(b"2" * 110)
        MODULE.install_library_index([
            {
                "path": str(indexed_root), "dir": str(indexed_root.parent),
                "base": indexed_root.name, "ext": "", "root": str(indexed_root),
                "rootKind": "sorted", "is_dir": 1, "size": 0, "modifiedAt": 0,
            },
            {
                "path": str(indexed_folder), "dir": str(indexed_root),
                "base": indexed_folder.name, "ext": "", "root": str(indexed_root),
                "rootKind": "sorted", "is_dir": 1, "size": 0, "modifiedAt": 0,
            },
            {
                "path": str(first),
                "dir": str(indexed_folder), "base": first.name,
                "ext": ".mkv", "root": str(indexed_root), "rootKind": "sorted",
                "is_dir": 0, "size": first.stat().st_size, "modifiedAt": 0,
            },
            {
                "path": str(second),
                "dir": str(indexed_folder), "base": second.name,
                "ext": ".mkv", "root": str(indexed_root), "rootKind": "sorted",
                "is_dir": 0, "size": second.stat().st_size, "modifiedAt": 0,
            },
        ])
        original_indexed_path_is_fresh = MODULE.indexed_path_is_fresh
        MODULE.indexed_path_is_fresh = lambda _path: True
        try:
            assert MODULE.matching_dirs(indexed_root, ("Indexed Show",), 1) == [indexed_folder]
            assert MODULE.episode_set(indexed_folder, 1, ("Indexed Show",)) == {1, 2}
            assert MODULE.library_video_count(indexed_folder) == 2
        finally:
            MODULE.indexed_path_is_fresh = original_indexed_path_is_fresh
            MODULE.reset_library_index()

    original_urlopen = MODULE.urlopen
    original_media_ops_url = os.environ.get("MEDIA_OPS_URL")
    request_seen = []

    class SnapshotResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"entries": [{
                "path": "/indexed/Show S01 [2of_w0]",
                "dir": "/indexed",
                "base": "Show S01 [2of_w0]",
                "ext": "",
                "root": "/indexed",
                "rootKind": "sorted",
                "is_dir": 1,
                "modifiedAt": 0,
            }]}).encode("utf-8")

    def fake_urlopen(request, timeout):
        request_seen.append((request.full_url, request.method, timeout, json.loads(request.data)))
        return SnapshotResponse()

    try:
        os.environ["MEDIA_OPS_URL"] = "http://127.0.0.1:18080"
        MODULE.urlopen = fake_urlopen
        assert MODULE.load_library_index([]) == 1
        assert request_seen and request_seen[0][0] == "http://127.0.0.1:18080/api/media-ops/library-snapshot"
        assert request_seen[0][1] == "POST" and request_seen[0][2] == 60
        assert "/media/kyz/sshflashtor/_as" in request_seen[0][3]["roots"]
        assert MODULE.indexed_entry(Path("/indexed/Show S01 [2of_w0]")) is not None
    finally:
        MODULE.urlopen = original_urlopen
        if original_media_ops_url is None:
            os.environ.pop("MEDIA_OPS_URL", None)
        else:
            os.environ["MEDIA_OPS_URL"] = original_media_ops_url
        MODULE.reset_library_index()

    original_manual_rows = MODULE._MANUAL_ALIAS_ROWS
    original_urlopen = MODULE.urlopen
    original_media_ops_url = os.environ.get("MEDIA_OPS_URL")

    class AliasResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"content": (
                "alias\tcanonical_title\tseason\tmapping_type\tactive\n"
                "Family\tFamily, Gajokgyehoek\t1\talias_append\tyes\n"
            )}).encode("utf-8")

    def fake_alias_urlopen(request, timeout):
        assert request.full_url == "http://127.0.0.1:18080/api/media-ops/title-aliases"
        assert request.method == "GET" and timeout == 30
        return AliasResponse()

    try:
        os.environ["MEDIA_OPS_URL"] = "http://127.0.0.1:18080"
        MODULE.urlopen = fake_alias_urlopen
        MODULE._MANUAL_ALIAS_ROWS = None
        aliases = MODULE.manual_alias_rows()
        assert aliases[0]["canonical_title"] == "Family, Gajokgyehoek", aliases
    finally:
        MODULE.urlopen = original_urlopen
        MODULE._MANUAL_ALIAS_ROWS = original_manual_rows
        if original_media_ops_url is None:
            os.environ.pop("MEDIA_OPS_URL", None)
        else:
            os.environ["MEDIA_OPS_URL"] = original_media_ops_url

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        folder = root / "Show S01 [1of_w0]"
        folder.mkdir()
        video = folder / "Show S01E01.mkv"
        video.write_bytes(b"x")
        stat = video.stat()
        MODULE.install_library_index([
            {
                "path": str(folder), "dir": str(root), "base": folder.name,
                "ext": "", "root": str(root), "rootKind": "sorted",
                "is_dir": 1, "size": 0, "modifiedAt": folder.stat().st_mtime_ns // 1_000_000,
            },
            {
                "path": str(video), "dir": str(folder), "base": video.name,
                "ext": ".mkv", "root": str(root), "rootKind": "sorted",
                "is_dir": 0, "size": stat.st_size, "modifiedAt": stat.st_mtime_ns // 1_000_000,
            },
        ])
        original_indexed_path_is_fresh = MODULE.indexed_path_is_fresh
        MODULE.indexed_path_is_fresh = lambda _path: True
        try:
            assert MODULE.library_file_size(video) == 1
            video.write_bytes(b"replaced in place")
            assert MODULE.library_file_size(video) == len(b"replaced in place")
        finally:
            MODULE.indexed_path_is_fresh = original_indexed_path_is_fresh
            MODULE.reset_library_index()

    keeper_move = {
        "action": "move_remove_qbt",
        "hash": "keeper",
        "source": "/library/keeper.mkv",
    }
    duplicate_delete = {
        "action": "delete_qbt_duplicate",
        "hash": "duplicate",
        "cleanup_path": "/library/keeper.mkv",
    }
    unrelated_move = {
        "action": "move_remove_qbt",
        "hash": "unrelated",
        "source": "/library/unrelated.mkv",
    }
    ordered_apply_rows = MODULE.order_apply_rows([keeper_move, unrelated_move, duplicate_delete])
    assert [row["hash"] for row in ordered_apply_rows] == ["duplicate", "keeper", "unrelated"]
    qbt_keeper_delete = {
        "action": "delete_qbt_duplicate",
        "hash": "qbt-keeper",
        "source": "/library/qbt-keeper.mkv",
        "cleanup_path": "/library/subsplease-keeper.mkv",
    }
    dependent_duplicate_delete = {
        "action": "delete_qbt_duplicate",
        "hash": "qbt-dependent",
        "source": "/library/qbt-dependent.mkv",
        "cleanup_path": "/library/qbt-keeper.mkv",
    }
    ordered_qbt_deletes = MODULE.order_apply_rows([qbt_keeper_delete, dependent_duplicate_delete])
    assert [row["hash"] for row in ordered_qbt_deletes] == [
        "qbt-dependent", "qbt-keeper",
    ], "duplicate relying on a qB-managed keeper must be removed before that keeper"

    for absolute in (13, 24):
        result = MODULE.global_anime_episode(
            f"[SubsPlease] Yasei no Last Boss ga Arawareta! - {absolute} (480p) [6FD5E1BF].mkv"
        )
        assert result and result[2:] == (2, absolute - 12, 12), result
    assert not MODULE.global_anime_episode("[ASW] Yasei no Last Boss ga Arawareta! - 25.mkv")

    black_clover_181 = MODULE.global_anime_episode(
        "[SubsPlease] Black Clover - 181 (480p) [hash].mkv"
    )
    assert black_clover_181 is not None
    assert black_clover_181[2:] == (2, 11, 13)
    black_clover_182 = MODULE.global_anime_episode(
        "[SubsPlease] Black Clover - 182 (480p) [hash].mkv"
    )
    assert black_clover_182 is not None
    assert black_clover_182[2:] == (2, 12, 13)
    with tempfile.TemporaryDirectory() as tmp:
        final = Path(tmp) / "_as"
        staging = Path(tmp) / "_as-new"
        staging.mkdir()
        season = final / "Black Clover S02 2026 [12Ew0]=check"
        season.mkdir(parents=True)
        for number in range(171, 183):
            (season / f"[SubsPlease] Black Clover - {number} (480p).mkv").touch()
        roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final, staging
        try:
            for name in (
                "[SubsPlease] Black Clover - 183 (480p) [A87443EA].mkv",
                "[Judas] Black Clover - S02E13.mkv",
            ):
                rule = MODULE.rule_for(None, {"name": name}, staging / name)
                assert rule and (rule.season, rule.episode, rule.total) == (2, 13, 13), rule
                assert rule.root == staging, rule
                target, _, old, existing, merges = MODULE.destination_for(rule)
                assert old == season and existing == set(range(1, 13)) and not merges
                assert target == final / "Black Clover S02 2026 [13Ew0]=check", target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = roots

    uncle_ep12 = MODULE.global_anime_episode(
        "[SubsPlease] Ojisan wa Kawaii Mono ga Osuki. - 12 (480p) [954EEFAB].mkv"
    )
    assert uncle_ep12 is not None
    assert uncle_ep12[2:] == (1, 12, 12)
    assert any("Uncle's Obsession with Cute Things" in alias for alias in uncle_ep12[1])

    yowaki_ep12 = MODULE.global_anime_episode(
        "[ASW] Yowaki Max - 12 [1080p HEVC][6EE897E6].mkv"
    )
    assert yowaki_ep12 is not None
    assert yowaki_ep12[2:] == (1, 12, 12)
    assert yowaki_ep12[1][0].startswith("Even Though I'm a Super Timid Noble Girl")

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        downloads = base / "Downloads"
        downloads.mkdir()
        items = []
        manifests: dict[str, list[dict[str, object]]] = {}
        for episode in (4, 7, 9):
            name = f"Dora.2024.S05E{episode:02d}.1080p.HEVC.x265-MeGusta.mkv"
            source = downloads / name
            source.write_bytes(bytes([episode]) * 100)
            torrent_hash = f"dora-s05-e{episode:02d}"
            items.append({
                "hash": torrent_hash,
                "name": name,
                "progress": 1,
                "amount_left": 0,
                "save_path": str(downloads),
                "content_path": str(source),
                "size": source.stat().st_size,
            })
            manifests[torrent_hash] = [{
                "name": name,
                "size": source.stat().st_size,
                "priority": 1,
            }]

        class DoraQbt:
            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if torrent_hash is None:
                    return items
                return [item for item in items if item["hash"] == torrent_hash]

            def files(self, torrent_hash: str) -> list[dict[str, object]]:
                return manifests[torrent_hash]

        try:
            for item in items:
                rule = MODULE.rule_for(None, item, Path(str(item["content_path"])))
                assert rule is not None and rule.kind == "anime_episode", rule
                assert rule.root == MODULE.ANIME_STAGING, rule
            planned = MODULE.build_plan(DoraQbt())
            assert len(planned) == 3, planned
            destinations = {row["destination_dir"] for row in planned}
            assert len(destinations) == 1, [row["destination_dir"] for row in planned]
            destination = Path(next(iter(destinations)))
            assert destination.parent == MODULE.ANIME_STAGING, destination
            assert destination.name.endswith("S05 2024 [4-4,7,9of_w0]"), destination
            with patch.object(MODULE, "append_directory_auxiliary_cleanup",
                              side_effect=ValueError("cleanup target changed during planning")):
                rejected = MODULE.build_plan(DoraQbt())
            assert len(rejected) == 3
            assert all(r["status"] == "review" and r["action"] == "review" for r in rejected)
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        existing = MODULE.ANIME_FINAL / "Sample, Sample JP S01 2026 [1of_w0]"
        existing.mkdir()
        (existing / "Sample.S01E01.mkv").write_bytes(b"episode one")
        try:
            rule = MODULE.Rule(
                "sample_s01", "anime_episode", MODULE.ANIME_STAGING,
                "Sample, Sample JP", ("Sample", "Sample JP"), 1, 2, year=2026,
            )
            target, _, rename_from, episodes, merge_sources = MODULE.destination_for(rule)
            assert target.parent == MODULE.ANIME_STAGING, target
            assert rename_from == existing, (rename_from, existing)
            assert episodes == {1}, episodes
            assert merge_sources == []
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        existing_dir = MODULE.ANIME_STAGING / "VERTEX FORCE S01 2026 [11of_w0]=check"
        existing_dir.mkdir()
        for episode in range(1, 12):
            (existing_dir / f"[SubsPlease] VERTEX FORCE - {episode:02d} (480p).mkv").write_bytes(b"episode")
        source = MODULE.ANIME_STAGING / "[SubsPlease] VERTEX FORCE - 12 (480p).mkv"
        try:
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None and rule.key == "vertex_force_s01", rule
            assert rule.total == 12 and rule.episode == 12 and "Bātekkusu Fōsu" in rule.aliases, rule
            target, _, rename_from, existing, _ = MODULE.destination_for(rule, source)
            assert existing == set(range(1, 12))
            assert rename_from == existing_dir
            assert target == MODULE.ANIME_FINAL / "VERTEX FORCE, Bātekkusu Fōsu S01 2026 [12Ew0]=check", target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        existing_dir = MODULE.ANIME_STAGING / (
            "Yowaki Max Reijou nanoni, Ratsuwan Konyakusha-sama no Kake ni Notte Shimatta, "
            "Even Though I'm a Super Timid Noble Girl, I Accepted the Bet From My Cunning Fiance "
            "S01 2026 [11of_w0]=check"
        )
        existing_dir.mkdir()
        for episode in range(1, 12):
            (existing_dir / f"[ASW] Yowaki Max - {episode:02d} [1080p HEVC].mkv").write_bytes(b"episode")
        source = MODULE.ANIME_STAGING / "[ASW] Yowaki Max - 12 [1080p HEVC].mkv"
        try:
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None and rule.total == 12 and rule.episode == 12, rule
            assert rule.key == "yowaki_max_s01", rule
            target, _, rename_from, existing, _ = MODULE.destination_for(rule, source)
            assert existing == set(range(1, 12))
            assert rename_from == existing_dir
            assert target.parent == MODULE.ANIME_FINAL, target
            assert target.name.startswith("Even Though I'm a Super Timid Noble Girl"), target
            assert target.name.endswith("[12Ew0]=check"), target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        existing_dir = MODULE.ANIME_STAGING / (
            "Ojisan wa Kawaii Mono ga Osuki, Uncle's Obsession with Cute Things "
            "S01 2026 [11of_w0]=check"
        )
        existing_dir.mkdir()
        for episode in range(1, 12):
            name = f"[SubsPlease] Ojisan wa Kawaii Mono ga Osuki. - {episode:02d} (480p).mkv"
            (existing_dir / name).write_bytes(b"episode")
        source = MODULE.ANIME_STAGING / "[SubsPlease] Ojisan wa Kawaii Mono ga Osuki. - 12 (480p).mkv"
        try:
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None and rule.episode == 12 and rule.total == 12, rule
            target, _, rename_from, existing, _ = MODULE.destination_for(rule, source)
            assert existing == set(range(1, 12))
            assert rename_from == existing_dir
            assert target == MODULE.ANIME_FINAL / (
                "Ojisan wa Kawaii Mono ga Osuki, Uncle's Obsession with Cute Things "
                "S01 2026 [12Ew0]=check"
            ), target
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    class ManagedPathQbt:
        @staticmethod
        def info() -> list[dict[str, object]]:
            return [
                {"hash": "selected", "content_path": "/library/Season/E04.mkv"},
                {"hash": "other", "content_path": "/library/Season/E05.mkv"},
            ]

        @staticmethod
        def files(torrent_hash: str) -> list[dict[str, object]]:
            episode = "E04.mkv" if torrent_hash == "selected" else "E05.mkv"
            return [{"name": episode, "size": 100, "priority": 1}]

    remaining_paths = MODULE.current_qbt_paths(ManagedPathQbt(), exclude_hash="SELECTED")
    assert remaining_paths == [Path("/library/Season/E05.mkv")]
    assert MODULE.path_under(remaining_paths[0], Path("/library/Season"))
    assert MODULE.qbt_paths_from_infos(
        ManagedPathQbt.info(), exclude_hash="SELECTED"
    ) == [Path("/library/Season/E05.mkv")]

    class SharedRootQbt:
        @staticmethod
        def info() -> list[dict[str, object]]:
            return [
                {"hash": "selected", "content_path": "/library/_as-new"},
                {"hash": "other", "content_path": "/library/_as-new"},
            ]

        @staticmethod
        def files(torrent_hash: str) -> list[dict[str, object]]:
            name = "selected.mkv" if torrent_hash == "selected" else "other.mkv"
            return [{"name": name, "size": 100, "priority": 1}]

    shared_root = SharedRootQbt()
    assert MODULE.qbt_paths_from_infos(
        shared_root.info(), exclude_hash="SELECTED", client=shared_root
    ) == [Path("/library/_as-new/other.mkv")]
    assert MODULE.qbt_title_matches(
        [{"name": "You.Are.Desire.S01.1080p"}, {"name": "Different Drama"}],
        "You Are Desire",
    ) == [{"name": "You.Are.Desire.S01.1080p"}]
    all_qbt = [{"name": "You.Are.Desire.S01.1080p"}, {"name": "Different Drama"}]
    assert MODULE.qbt_title_matches(all_qbt, "all") == all_qbt
    assert MODULE.qbt_title_matches(all_qbt, "*") == all_qbt

    for query, expected_alias in (
        ("[Judas] Dan Da Dan (Season 02) [BD]", "Dandadan"),
        ("[Judas] Red River Season 01", "Sora wa Akai Kawa no Hotori"),
        ("[Judas] Vlad Love Season 01", "Vlad Love"),
        ("[Judas] Youjo Senki Season 02", "The Saga of Tanya the Evil"),
        ("[Judas] Ranma (2024) S03E12", "Ranma 1-2 2024"),
        ("[Judas] Beerus - S01E11.mkv", "Beerus"),
        ("[SubsPlease] Meitantei Precure! - 46 (480p)", "Star Detective Precure"),
        ("My.Girlfriends.Friend.S01E12.mkv", "My Girlfriend's Friend"),
    ):
        display, aliases = MODULE.known_anime_aliases(query)
        assert expected_alias in aliases, (query, display, aliases)

    canonical_batch_titles = (
        (
            "[Judas] Uchi no Otouto-domo ga Sumimasen (Please Excuse My Younger Brothers) "
            "(Season 01) [1080p][HEVC x265 10bit][Multi-Subs]",
            "Please Excuse My Younger Brothers, Uchi no Otouto-domo ga Sumimasen",
        ),
        (
            "[Judas] Paripi Koumei (Ya Boy Kongming!) (Season 01) [BD 1080p][HEVC x265 10bit]",
            "Paripi Koumei, Ya Boy Kongming!",
        ),
        (
            "[Judas] Yuusha ga Shinda! (The Legendary Hero Is Dead!) (Season 01) [1080p][HEVC x265]",
            "Yuusha ga Shinda!, The Legendary Hero Is Dead!",
        ),
        (
            "[Judas] Yoku Wakaru Gendai Mahou (Modern Magic Made Simple) (Season 01) [BD 1080p][HEVC x265]",
            "Yoku Wakaru Gendai Mahou, Modern Magic Made Simple",
        ),
        (
            "[Judas] Kinsou no Vermeil Gakeppuchi Majutsushi wa Saikyou no Yakusai to Mahou Sekai o Tsukisusumu "
            "(Vermeil in Gold) (Season 01) [1080p][HEVC x265 10bit]",
            "Kinsou no Vermeil, Vermeil in Gold",
        ),
    )
    holmes = "Holmes of Kyoto, Kyoto Teramachi Sanjou no Holmes"
    for query in (
        "[zza] Kyoto Teramachi Sanjou no Holmes [1080p.x265][multisubs:eng,ara,fre,ger,ita,por,rus,spa][Vostfr]",
        "Kyoto Teramachi Sanjo no Holmes", "Holmes of Kyoto", holmes,
    ):
        display, aliases = MODULE.known_anime_aliases(MODULE.display_title(query))
        assert display == holmes, (query, display)
        assert "Kyoto Teramachi Sanjou no Holmes" in aliases
    assert MODULE.known_anime_aliases("Sherlock Holmes")[0] != holmes

    elf = ("The Reincarnated Elf Left on a Journey to Master His Magic and "
           "With His Extra Lifespan Became a Living Legend")
    label = "Tensei Elf, " + elf
    for query in (
        "Tensei Elf", elf.replace(" ", "."), label,
        "Majutsu wo Kiwamete Tabi ni Deta Tensei Elf, Moteamashita Jumyo de Ikeru Densetsu to Naru",
    ):
        display, aliases = MODULE.known_anime_aliases(query)
        assert display == label and "Tensei Elf" in aliases and elf in aliases, (query, display)
    assert MODULE.known_anime_aliases("Tensei Elf Specials")[0] != label

    for query, expected_display in canonical_batch_titles:
        title = MODULE.display_title(query)
        display, aliases = MODULE.known_anime_aliases(title)
        assert display == expected_display, (query, title, display, aliases)

    with tempfile.TemporaryDirectory() as temp:
        anime_final = Path(temp) / "_as"
        anime_staging = Path(temp) / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        original_final, original_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        try:
            release = "[Judas] Watashi ni Tenshi ga Maiorita (Season 1 + OVA) [BD 1080p][HEVC x265 10bit][Multi-Subs]"
            wataten = "Watashi ni Tenshi ga Maiorita!, Wataten! An Angel Flew Down to Me S01 2019"
            source = anime_staging / (wataten + " [0of12Ew0]") / release / "[Judas] Watashi ni Tenshi ga Maiorita - S01E01.mkv"
            bonus = anime_staging / "Watashi ni Tenshi ga Maiorita! [13-13of_w0]"
            bonus.mkdir()
            (bonus / "[HorribleSubs] Watashi ni Tenshi ga Maiorita! - 13.mkv").write_bytes(b"OVA")
            entries = [{"name": f"{release}/[Judas] Watashi ni Tenshi ga Maiorita - S01E{i:02d}.mkv",
                        "priority": 1} for i in range(1, 13)]
            entries.append({"name": f"{release}/S01OVA.mkv", "priority": 0})
            class WatatenClient:
                def files(self, digest):
                    return entries
            for count in (12, 11):
                entries[11]["priority"] = int(count == 12)
                rule = MODULE.rule_for(WatatenClient(), {"name": release, "hash": "a"*40}, source)
                destination, _, old, _, peers = MODULE.destination_for(rule, source)
                expected = anime_final / (wataten+" [12Ew0]") if count == 12 else anime_staging / (wataten+" [11of12Ew0]")
                assert destination == expected and not old and not peers, (destination, old, peers)
            legacy_cases = (
                (
                    "Paripi Koumei, Ya Boy Kongming! S01 2022 [12Ew0]",
                    ("Paripi Koumei", "Ya Boy Kongming!"),
                ),
                (
                    "Yuusha ga Shinda!, The Legendary Hero is Dead! [12Ew1]=next2watchX",
                    ("Yuusha ga Shinda!", "The Legendary Hero Is Dead!"),
                ),
                (
                    "Yoku Wakaru Gendai Mahou, Modern Magic Made Simple [12Ew0]",
                    ("Yoku Wakaru Gendai Mahou", "Modern Magic Made Simple"),
                ),
                (
                    "Kinsou no Vermeil, Vermeil in Gold [12Ew0]",
                    ("Kinsou no Vermeil", "Vermeil in Gold"),
                ),
            )
            for old_name, aliases in legacy_cases:
                legacy = anime_final / old_name
                legacy.mkdir()
                assert MODULE.matching_dirs(anime_final, aliases, 1) == [legacy]
                rule = MODULE.Rule(
                    "canonical_anime_s01", "anime_batch", anime_final,
                    ", ".join(aliases), aliases, 1, 12, total=12,
                )
                destination, _, rename_from, _, merge_sources = MODULE.destination_for(rule)
                watch_state = MODULE.folder_marker_metadata(old_name)[1]
                expected = anime_final / f"{', '.join(aliases)} S01 [12E{watch_state}]"
                assert destination == expected, (aliases, destination, expected)
                assert rename_from == legacy and merge_sources == []
                legacy.rmdir()
            title = "Please Excuse My Younger Brothers, Uchi no Otouto-domo ga Sumimasen"
            legacy = anime_final / f"{title} S01 2026 [24Ew0]"
            legacy.mkdir()
            batch = canonical_batch_titles[0][0]
            hints = MODULE.library_title_hints([{"name": batch}])
            for alias in title.split(", "):
                assert MODULE.norm(alias) in hints
            display, aliases = MODULE.known_anime_aliases(MODULE.display_title(batch))
            assert MODULE.matching_dirs(anime_final, aliases, 1) == [legacy]
            assert not MODULE.matching_dirs(anime_final, aliases, 2)
            rule = MODULE.Rule("generic_anime_batch", "anime_batch", anime_final, display, aliases, 1, 24)
            assert MODULE.destination_for(rule)[:3] == (legacy, legacy, None)
            assert MODULE.known_anime_aliases("Uchi no Otouto OVA")[0] != display
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = original_final, original_staging

    robot_plus_display, robot_plus_aliases = MODULE.known_anime_aliases(
        MODULE.display_title("[HorribleSubs] Robot Girls Z Plus (01-06) [1080p] (Batch)")
    )
    assert robot_plus_display == "Robot Girls Z Plus, Robotto Garuzu Zetto Plus", robot_plus_display
    assert "Robot Girls Z" not in robot_plus_aliases, robot_plus_aliases

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        base_series = MODULE.ANIME_STAGING / "Robot Girls Z S01 [1-3of_w0]"
        base_series.mkdir()
        for episode in range(1, 4):
            (base_series / f"Robot.Girls.Z.S01E{episode:02d}.mkv").write_bytes(b"base")
        plus_series = MODULE.ANIME_STAGING / "Robot Girls Z Plus, Robotto Garuzu Zetto Plus S01 2015 [0of_w0]=check"
        plus_batch = plus_series / "[HorribleSubs] Robot Girls Z Plus (01-06) [1080p] (Batch)"
        plus_batch.mkdir(parents=True)
        plus_members = []
        for episode in range(1, 7):
            name = f"[HorribleSubs] Robot Girls Z Plus - {episode:02d} [1080p].mkv"
            path = plus_batch / name
            path.write_bytes(b"plus")
            plus_members.append({"name": f"{plus_batch.name}/{name}", "size": 4, "priority": 1})

        class RobotPlusQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return plus_members

        plus_name = "[HorribleSubs] Robot Girls Z Plus (01-06) [1080p] (Batch)"
        plus_source = plus_batch / "[HorribleSubs] Robot Girls Z Plus - 01 [1080p].mkv"
        info = {
            "hash": "robot-plus",
            "name": plus_name,
            "save_path": str(MODULE.ANIME_STAGING),
            "content_path": str(plus_batch),
        }
        try:
            rule = MODULE.rule_for(RobotPlusQbt(), info, plus_source)
            assert rule is not None, "Robot Girls Z Plus batch did not classify"
            assert rule.key == "robot_girls_z_plus_s01", rule
            assert rule.kind == "anime_batch" and rule.total == 6 and rule.year == 2015, rule
            target, _, rename_from, _, merge_sources = MODULE.destination_for(rule, plus_source)
            assert target == MODULE.ANIME_FINAL / "Robot Girls Z Plus, Robotto Garuzu Zetto Plus S01 2015 [6Ew0]", target
            assert rename_from is None and merge_sources == [], (rename_from, merge_sources)
            manifest = [
                {"name": item["name"], "size": item["size"]}
                for item in plus_members
            ]
            assert MODULE.plan_qbt_batch_duplicate_keepers(
                manifest, rule, [base_series], [],
            ) is None, "base Robot Girls Z episodes must not be treated as Plus duplicates"
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        old_load_index = MODULE.load_library_index
        old_verify = MODULE.verify_media_integrity
        old_mount_preflight = MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        legacy = MODULE.ANIME_STAGING / "Robot Girls Z [1of_w0]"
        legacy.mkdir()
        old_batch = legacy / "[DeadFish] Robot Girls Z - 01v2 - 03v2 - Batch [720p][AAC].mp4"
        old_batch.write_bytes(b"verified existing episodes 1-3")
        partfile = legacy / f".{'b' * 40}.parts"
        partfile.write_bytes(b"qB skipped-file part data")
        torrent_name = "[Tanoshi] Robot Girls Z 01-09 [BD 1080p Hi10P FLAC]"
        wrapper = legacy / torrent_name
        wrapper.mkdir()
        qbt_names = (
            f"{torrent_name}/[Tanoshi] Robot Girls Z - 01 (1-3) [BD 1080p Hi10P FLAC].mkv",
            f"{torrent_name}/[Tanoshi] Robot Girls Z - 02 (4-6) [BD 1080p Hi10P FLAC].mkv",
            f"{torrent_name}/[Tanoshi] Robot Girls Z - 03 (7-9) [BD 1080p Hi10P FLAC].mkv",
        )
        qbt_sizes = (120, 125, 130)
        qbt_entries = [
            {"name": name, "size": size, "priority": 0 if index == 0 else 1}
            for index, (name, size) in enumerate(zip(qbt_names, qbt_sizes))
        ]
        for entry in qbt_entries[1:]:
            path = legacy / str(entry["name"])
            path.write_bytes(bytes([len(path.name)]) * int(entry["size"]))

        class RobotGirlsZBatchQbt:
            def __init__(self) -> None:
                self.save_path = legacy
                self.content_path = wrapper
                self.removed = False

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "b" * 40):
                    return []
                return [{
                    "hash": "b" * 40,
                    "name": torrent_name,
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(self.save_path),
                    "content_path": str(self.content_path),
                    "size": sum(qbt_sizes[1:]),
                }]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return qbt_entries

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                location.mkdir(parents=True, exist_ok=True)
                for entry in qbt_entries[1:]:
                    relative = Path(str(entry["name"]))
                    source_path = self.save_path / relative
                    destination_path = location / relative
                    destination_path.parent.mkdir(parents=True, exist_ok=True)
                    source_path.rename(destination_path)
                if self.content_path.is_dir() and not any(self.content_path.iterdir()):
                    self.content_path.rmdir()
                self.save_path = location
                self.content_path = location / torrent_name

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        try:
            MODULE.load_library_index = lambda *_args: 0
            MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE = False
            qbt = RobotGirlsZBatchQbt()
            source = wrapper / Path(qbt_names[1]).name
            route_details = MODULE.robot_girls_z_grouped_route_details(qbt, qbt.info()[0], source)
            assert route_details["eligible"], route_details
            rule = MODULE.rule_for(qbt, qbt.info()[0], source)
            assert rule is not None, "the exact Robot Girls Z grouped batch did not classify"
            assert rule.key == "robot_girls_z_s01_grouped_batch", rule
            assert rule.kind == "anime_batch" and rule.total == 9 and rule.episode == 9, rule
            planned = MODULE.build_plan(qbt)
            assert len(planned) == 1 and planned[0]["status"] == "apply", planned
            assert planned[0]["action"] == "merge_qbt_batch", planned[0]
            target = Path(planned[0]["destination_dir"])
            assert target == MODULE.ANIME_FINAL / "Robot Girls Z, Robotto Garuzu Zetto S01 2014 [9Ew0]", target
            keepers = json.loads(planned[0]["batch_keeper_plan"])
            assert [(item["episode"], item["origin"]) for item in keepers] == [
                (1, "existing"), (4, "qbt"), (7, "qbt"),
            ], keepers
            assert json.loads(planned[0]["cleanup_extras"]) == [{
                "path": str(partfile),
                "size": partfile.stat().st_size,
                "sha256": MODULE.sha256_file(partfile),
            }]

            MODULE.verify_media_integrity = MODULE.sha256_file
            applied = MODULE.apply_rows(qbt, planned)
            assert applied[0]["result"] == "merged_qbt_batch_and_qbt_removed", applied[0]
            assert qbt.removed
            assert {path.name for path in target.iterdir() if path.is_file()} == {
                old_batch.name,
                Path(qbt_names[1]).name,
                Path(qbt_names[2]).name,
            }
            assert not legacy.exists(), f"old staging directory remains: {legacy}"
            assert not partfile.exists(), f"qB partfile remains: {partfile}"
            assert MODULE.verify_rows(qbt, planned, applied) == 0
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging
            MODULE.load_library_index = old_load_index
            MODULE.verify_media_integrity = old_verify
            MODULE.MEDIA_MOUNT_PREFLIGHT_ACTIVE = old_mount_preflight

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final = MODULE.ANIME_FINAL
        MODULE.ANIME_FINAL = base / "_as"
        checked = MODULE.ANIME_FINAL / (
            "Robot Girls Z Specials, Robotto Garuzu Zetto Specials 2014 [3Ew0]=check"
        )
        batch = checked / "[Anonymous]_Robot_Girls_Z_specials"
        batch.mkdir(parents=True)
        entries = []
        for episode in ("3.5", "6.5", "9.5"):
            name = f"[Anonymous]_Robot_Girls_Z_-_{episode}_(BDRip_1920x1080_x264_FLAC).mkv"
            path = batch / name
            path.write_bytes(b"robot girls special")
            entries.append({"name": f"{batch.name}/{name}", "size": path.stat().st_size, "priority": 1})

        class RobotSpecialsQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        info = {
            "hash": "robot-specials",
            "name": "Robot Girls Z specials",
            "save_path": str(checked),
            "content_path": str(batch),
        }
        try:
            rule = MODULE.rule_for(RobotSpecialsQbt(), info, batch / Path(entries[0]["name"]).name)
            assert rule is not None, "Robot Girls Z Specials batch did not classify"
            assert rule.key == "robot_girls_z_specials", rule
            assert rule.kind == "anime_batch" and rule.episode == 3 and rule.total == 3, rule
            target, _, rename_from, _, merge_sources = MODULE.destination_for(
                rule, batch / Path(entries[0]["name"]).name,
            )
            assert target == MODULE.ANIME_FINAL / checked.name.removesuffix("=check"), target
            assert rename_from is None and merge_sources == [], (rename_from, merge_sources)
        finally:
            MODULE.ANIME_FINAL = old_final

    assert MODULE.global_anime_season_total("The Cold Sato-san is Only Sweet to Me S01E12", 1) == 12
    sato_display, sato_aliases = MODULE.known_anime_aliases("The Cold Sato-san is Only Sweet to Me S01E12")
    assert "Shiotaiou no Satou-san ga Ore ni dake Amai" in sato_aliases, (sato_display, sato_aliases)
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        season = MODULE.ANIME_FINAL / "Shiotaiou no Satou-san ga Ore ni dake Amai, The Cold Sato-san is Only Sweet to Me S01 2026 [12Ew0]=check"
        season.mkdir()
        for episode in range(1, 13):
            (season / f"The.Cold.Sato-san.S01E{episode:02d}.mkv").write_bytes(b"episode")
        source = MODULE.ANIME_STAGING / "[Trix] The Cold Sato-san is Only Sweet to Me S01E12.mkv"
        source.write_bytes(b"replacement")
        try:
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None and rule.total == 12, rule
            target, _, rename_from, episodes, merge_sources = MODULE.destination_for(rule, source)
            assert target.parent == MODULE.ANIME_FINAL, target
            assert episodes == set(range(1, 13)), episodes
            assert rename_from is None and merge_sources == [], (rename_from, merge_sources)
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    route_cases = (
        (
            "[SubsPlease] Ace of Diamond Act II S2 - 25 (480p) [65733CF2].mkv",
            Path("/media/kyz/sshflashtor/_as-new/[SubsPlease] Ace of Diamond Act II S2 - 25.mkv"),
            "anime_episode", 4, 25, 25, "Ace of the Diamond Act II Second Season",
        ),
        (
            "[SubsPlease] Ace of Diamond Act II S2 - 24 (480p) [042F58A4].mkv",
            Path("/media/kyz/sshflashtor/_as-new/[SubsPlease] Ace of Diamond Act II S2 - 24.mkv"),
            "anime_episode", 4, 24, 25, "Ace of the Diamond Act II Second Season",
        ),
        (
            "[Judas] Ranma (2024) - S03E12.mkv",
            Path("/media/kyz/sshflashtor/_as-new/[Judas] Ranma (2024) - S03E12.mkv"),
            "anime_episode", 3, 12, 12, "Ranma ½ 2024",
        ),
        (
            "[SubsPlease] Meitantei Precure! - 46 (480p) [C012F357].mkv",
            Path("/media/kyz/sshflashtor/_as-new/[SubsPlease] Meitantei Precure! - 46.mkv"),
            "anime_episode", 1, 46, None, "Star Detective Precure",
        ),
        (
            "My.Girlfriends.Friend.S01E12.episode.12.720p.UNCENSORED.mkv",
            Path("/media/kyz/sshflashtor/_as-new/My.Girlfriends.Friend.S01E12.mkv"),
            "anime_episode", 1, 12, 12, "My Girlfriend's Friend",
        ),
        (
            "Dynamite Kiss S01E13 1080p NF WEB-DL",
            Path("/media/kyz/sshglashtor/_es2sort/Dynamite Kiss S01E13.mkv"),
            "live_action_episode", 1, 13, 14, "Dynamite Kiss",
        ),
        (
            "Sacred Jewel S01E06 1080p HEVC x265-MeGusta",
            Path("/media/kyz/Sea8TBG/Downloads/_ws2sort/Sacred.Jewel.S01E06.mkv"),
            "live_action_episode", 1, 6, 14, "Sacred Jewel",
        ),
        (
            "It's.Okay.to.Not.Be.Okay.S01.2020.1080p.NF.WEBRip.DDP2.0.x265-RL [Korean Drama]",
            Path("/media/kyz/sshglashtor/_es2sort/Its.Okay.to.Not.Be.Okay.S01.2020.1080p.NF.WEBRip.DDP2.0.x265-RL/Its.Okay.to.Not.Be.Okay.S01.E03.1080p.NF.WEBRip.DDP2.0.x265-RL.mkv"),
            "live_action_episode", 1, 3, 16, "Saikojiman Gwaenchana",
        ),
    )
    for name, source, kind, season, episode, total, title in route_cases:
        route = MODULE.rule_for(None, {"name": name}, source)
        assert route is not None, name
        assert (route.kind, route.season, route.episode, route.total) == (
            kind, season, episode, total,
        ), (name, route)
        assert title in route.display, (name, route.display)

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old_eastern_final, old_eastern_staging = MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING
        MODULE.EASTERN_FINAL = root / "_es"
        MODULE.EASTERN_STAGING = root / "_es2sort"
        MODULE.EASTERN_FINAL.mkdir()
        MODULE.EASTERN_STAGING.mkdir()
        existing = MODULE.EASTERN_FINAL / "Its Okay to Not Be Okay S01 2020 KOREAN [16Ew0]"
        existing.mkdir()
        for episode in range(1, 17):
            name = f"Its.Okay.to.Not.Be.Okay.S01.E{episode:02d}.1080p.NF.WEBRip.DDP2.0.x265-RL.mkv"
            (existing / name).write_bytes(b"episode")
        source = MODULE.EASTERN_STAGING / (
            "Its.Okay.to.Not.Be.Okay.S01.E03.1080p.NF.WEBRip.DDP2.0.x265-RL.mkv"
        )
        try:
            route = MODULE.rule_for(None, {
                "name": "It's.Okay.to.Not.Be.Okay.S01.2020.1080p.NF.WEBRip.DDP2.0.x265-RL [Korean Drama]",
            }, source)
            assert route is not None and route.key == "its_okay_to_not_be_okay_2020", route
            target, _, rename_from, episodes, merge_sources = MODULE.destination_for(route, source)
            assert target == MODULE.EASTERN_FINAL / (
                "It's Okay to Not Be Okay, Saikojiman Gwaenchana S01 2020 [16Ew0]"
            ), target
            assert rename_from == existing and episodes == set(range(1, 17)), (
                rename_from, episodes,
            )
            assert merge_sources == [], merge_sources
        finally:
            MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = old_eastern_final, old_eastern_staging

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = root / "_as"
        MODULE.ANIME_STAGING = root / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        ranma_2024 = MODULE.ANIME_STAGING / "Ranma 1-2 2024 S03 2026 [11of_w0]=check"
        ranma_1989 = MODULE.ANIME_STAGING / "Ranma 1-2 1989 S03 1990 [11of_w0]"
        ranma_2024.mkdir()
        ranma_1989.mkdir()
        aliases = ("Ranma ½ 2024", "Ranma 1/2 2024", "Ranma 1-2 2024")
        assert MODULE.matching_dirs(MODULE.ANIME_STAGING, aliases, 3) == [ranma_2024]
        rule = MODULE.Rule(
            "ranma_2024_s03", "anime_episode", MODULE.ANIME_STAGING,
            ", ".join(aliases), aliases, 3, 12, year=2024, total=12,
        )
        target, _, rename_from, _, merge_sources = MODULE.destination_for(
            rule, root / "Ranma.2024.S03E12.mkv",
        )
        assert rename_from == ranma_2024
        assert target == MODULE.ANIME_FINAL / (
            "Ranma ½ 2024, Ranma 1/2 2024, Ranma 1-2 2024 S03 2026 [12Ew0]=check"
        ), target
        assert not merge_sources
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = root / "_as"
        MODULE.ANIME_STAGING = root / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        final = MODULE.ANIME_FINAL / "Meitantei Precure! S01 [36of_w0]"
        staging = MODULE.ANIME_STAGING / "Star Detective Precure, Meitantei Precure! S01 2026 [36-44of_w0]=check"
        final.mkdir()
        staging.mkdir()
        (final / "Meitantei.Precure.S01E36.mkv").write_bytes(b"episode 36")
        for episode in range(36, 45):
            (staging / f"Star.Detective.Precure.S01E{episode:02d}.mkv").write_bytes(b"episode")
        rule = MODULE.Rule(
            "star_detective_precure_s01", "anime_episode", MODULE.ANIME_STAGING,
            "Star Detective Precure, Meitantei Precure!",
            ("Star Detective Precure", "Meitantei Precure!"), 1, 46, year=2026,
        )
        target, _, rename_from, existing, merge_sources = MODULE.destination_for(
            rule, root / "Star.Detective.Precure.S01E46.mkv",
        )
        assert target.parent == MODULE.ANIME_STAGING, target
        assert "[36-44,46of_w0]" in target.name, target
        assert rename_from == staging
        assert existing == set(range(36, 45))
        assert merge_sources == [final]
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_final, old_staging = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL = base / "_as"
        MODULE.ANIME_STAGING = base / "_as-new"
        MODULE.ANIME_FINAL.mkdir()
        MODULE.ANIME_STAGING.mkdir()
        existing = MODULE.ANIME_STAGING / "DAN DA DAN S02 [7-10of_w0]"
        existing.mkdir()
        for episode in range(7, 11):
            (existing / f"DAN.DA.DAN.S02E{episode:02d}.mkv").write_bytes(b"episode")
        source = MODULE.ANIME_STAGING / "[Judas] Dan Da Dan - S02E01.mkv"
        try:
            display, aliases = MODULE.known_anime_aliases(
                "[Judas] Dan Da Dan (Season 02) [BD]"
            )
            rule = MODULE.Rule(
                "dan_da_dan_s02", "anime_batch", MODULE.ANIME_FINAL,
                display, aliases, 2, 12, total=12,
            )
            target, _, rename_from, _, merge_sources = MODULE.destination_for(rule, source)
            assert rename_from == existing
            assert target == MODULE.ANIME_FINAL / "Dan Da Dan, Dandadan S02 [12Ew0]"
            assert merge_sources == []
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_final, old_staging

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final, anime_staging = base / "_as", base / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        existing = anime_staging / "Dragon Ball Super: Beerus S01 2026 [11of_w0]=check"
        existing.mkdir()
        for episode in range(1, 12):
            path = existing / f"[SubsPlease] Dragon Ball Super - Beerus - {episode:02d} (480p).mkv"
            path.write_bytes(b"keeper" * (36 if episode == 11 else 1))
        keeper = existing / "[SubsPlease] Dragon Ball Super - Beerus - 11 (480p).mkv"
        source = anime_staging / "[Judas] Beerus - S01E11.mkv"
        source.write_bytes(b"source" * 108)

        original_roots = {"ANIME_FINAL": MODULE.ANIME_FINAL, "ANIME_STAGING": MODULE.ANIME_STAGING}
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        MODULE.existing_season_folders.cache_clear()
        try:
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None and rule.display == "Dragon Ball Super: Beerus", rule
            rule = MODULE.expand_manual_rule_aliases(rule)
            assert rule.display == "Dragon Ball Super: Beerus", rule
            assert "Beerus" in rule.aliases and "Dragon Ball Super: Beerus" in rule.aliases, rule
            target, _, rename_from, episodes, merge_sources = MODULE.destination_for(rule, source)
            assert target == existing and rename_from is None, (target, rename_from)
            assert episodes == set(range(1, 12)) and merge_sources == []
            decision, selected, cleanup = MODULE.choose_episode_keeper(
                MODULE.group_of(source.name), source.stat().st_size,
                MODULE.episode_files(existing, 1, 11, rule.aliases), source.name,
            )
            assert decision == "existing" and selected == keeper and cleanup == []
        finally:
            MODULE.existing_season_folders.cache_clear()
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = original_roots["ANIME_FINAL"], original_roots["ANIME_STAGING"]

    class SingleVideoManifestQbt:
        def __init__(self, files: list[dict[str, object]]) -> None:
            self.manifest = files

        def files(self, _torrent_hash: str) -> list[dict[str, object]]:
            return self.manifest

    expected_destination = Path("/library/Season/E04.mkv")
    assert MODULE.qbt_single_video_matches(
        SingleVideoManifestQbt([{"name": "E04.mkv", "size": 915}]),
        "selected", expected_destination, 915,
    )
    assert not MODULE.qbt_single_video_matches(
        SingleVideoManifestQbt([
            {"name": "E04.mkv", "size": 915}, {"name": "sample.mkv", "size": 5},
        ]),
        "selected", expected_destination, 915,
    )

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        roots = {
            "ANIME_FINAL": base / "_as",
            "ANIME_STAGING": base / "_as-new",
            "EASTERN_FINAL": base / "_es",
            "EASTERN_STAGING": base / "_es2sort",
            "WESTERN_FINAL": base / "_ws",
        }
        for root in roots.values():
            root.mkdir()
        slime = roots["ANIME_FINAL"] / (
            "Tensei Shitara Slime Datta Ken S01, That Time I Got Reincarnated as a Slime "
            "[12of24Ew0]"
        )
        slime.mkdir()
        for episode in range(1, 13):
            (slime / f"Tensei Shitara Slime Datta Ken - {episode:02d}.mkv").write_bytes(b"keeper")
        (roots["ANIME_FINAL"] / "Slime Diaries, Tensei Shitara Slime Datta Ken Nikki S01 [12Ew0]").mkdir()
        (roots["ANIME_FINAL"] / "Tensei Shitara Slime Datta Ken S01 Tensura Nikki Slime Diaries [12Ew0]").mkdir()
        (roots["ANIME_FINAL"] / "Tensei Shitara Slime Datta Ken S01 OVA, That Time I Got Reincarnated as a Slime [5EwE]").mkdir()
        (roots["ANIME_FINAL"] / "Tensei shita Daiseijo wa Seijo de Aru Koto wo Hitakakusu S01 [13Ew0]").mkdir()
        (roots["ANIME_FINAL"] / "Tensei Shitara Ken Deshita S01 [12Ew0]").mkdir()
        original_roots = {name: getattr(MODULE, name) for name in roots}
        for name, root in roots.items():
            setattr(MODULE, name, root)
        MODULE.existing_season_folders.cache_clear()
        try:
            aliases = (
                "That Time I Got Reincarnated as a Slime",
                "Tensei Shitara Slime Datta Ken",
            )
            assert MODULE.matching_dirs(roots["ANIME_FINAL"], aliases, 1) == [slime]

            source = roots["ANIME_STAGING"] / "[Judas] Tensei shita - S01E13.mkv"
            rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert rule is not None
            assert "That Time I Got Reincarnated as a Slime" in rule.aliases
            target, _, rename_from, episodes, merge_sources = MODULE.destination_for(rule, source)
            assert rename_from == slime
            assert episodes == set(range(1, 13))
            assert merge_sources == []
            assert target.parent == roots["ANIME_STAGING"]
            assert target.name.startswith(
                "That Time I Got Reincarnated as a Slime, Tensei Shitara Slime Datta Ken S01"
            )
            assert "13of24Ew0" in target.name
        finally:
            MODULE.existing_season_folders.cache_clear()
            for name, root in original_roots.items():
                setattr(MODULE, name, root)

    source = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "[SubsPlease] Tougen Anki - Nikko Kegon no Taki-hen - 06 (480p) [423A2C7C].mkv"
    )
    rule = MODULE.rule_for(None, {"name": source.name}, source)
    assert rule is not None
    assert (rule.season, rule.episode, rule.kind) == (2, 6, "anime_episode")
    assert rule.root == Path("/media/kyz/sshflashtor/_as-new")
    assert "Tougen Anki Nikko Kegon Falls Arc" in rule.aliases
    assert rule.year == 2026
    with tempfile.TemporaryDirectory() as temp:
        anime_staging = Path(temp) / "_as-new"
        season_dir = anime_staging / "Unmapped Show S02 [2-2of_w0]"
        season_dir.mkdir(parents=True)
        source = season_dir / "03.mkv"
        source.write_bytes(b"numbered episode")
        original_staging = MODULE.ANIME_STAGING
        MODULE.ANIME_STAGING = anime_staging
        try:
            contextual = MODULE.rule_for(None, {"name": "Unmapped Show S02"}, source)
            assert contextual is not None
            assert (contextual.kind, contextual.season, contextual.episode) == ("anime_episode", 2, 3)
            assert contextual.root == anime_staging
            assert contextual.display == "Unmapped Show"
        finally:
            MODULE.ANIME_STAGING = original_staging
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        eastern_final = base / "_es"
        eastern_staging = base / "_es2sort"
        eastern_final.mkdir()
        eastern_staging.mkdir()
        existing = eastern_final / "Family Matters S01, Gajokgyehoek 2024 [6Ew0]"
        nested = existing / "Family Matters [S01] (2024) WEB-DL 1080p"
        nested.mkdir(parents=True)
        for episode in range(1, 7):
            (nested / f"Family Matters S01E{episode:02d}.mkv").write_bytes(b"episode")
        original_alias_rows = MODULE.manual_alias_rows
        original_roots = {
            "EASTERN_FINAL": MODULE.EASTERN_FINAL,
            "EASTERN_STAGING": MODULE.EASTERN_STAGING,
            "REPO": MODULE.REPO,
        }
        MODULE.EASTERN_FINAL = eastern_final
        MODULE.EASTERN_STAGING = eastern_staging
        MODULE.REPO = base
        MODULE.manual_alias_rows = lambda: [{
            "alias": "Family Matters",
            "canonical_title": "Family Matters, Gajokgyehoek",
            "season": "1",
            "mapping_type": "alias_append",
            "active": "yes",
        }]
        MODULE.existing_season_folders.cache_clear()
        try:
            info = {"name": "Family Matters [S01] (2024) WEB-DL 1080p"}
            source = nested / "Family Matters S01E01.mkv"
            family_rule = MODULE.contextual_staging_rule(info, source, str(info["name"]))
            assert family_rule is not None and family_rule.display == "Family Matters", family_rule
            family_rule = MODULE.expand_manual_rule_aliases(family_rule)
            assert family_rule.aliases == ("Family Matters", "Gajokgyehoek"), family_rule
            target, _, rename_from, episodes, _ = MODULE.destination_for(family_rule, source)
            assert rename_from is None
            assert episodes == set(range(1, 7))
            assert target.parent == eastern_final
            assert target == existing

            qbt_files = [
                {
                    "name": f"{nested.name}/Family Matters S01E{episode:02d}.mkv",
                    "size": (nested / f"Family Matters S01E{episode:02d}.mkv").stat().st_size,
                    "priority": 1,
                }
                for episode in range(1, 7)
            ]
            qbt_info = {
                "hash": "family-matters-s01",
                "name": info["name"],
                "progress": 1,
                "amount_left": 0,
                "save_path": str(existing),
                "content_path": str(nested),
                "size": sum(int(item["size"]) for item in qbt_files),
            }

            class FamilyMattersQbt:
                def __init__(self) -> None:
                    self.removed = False
                    self.location_calls: list[Path] = []

                def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                    if self.removed or torrent_hash not in (None, "family-matters-s01"):
                        return []
                    return [qbt_info]

                @staticmethod
                def files(_torrent_hash: str) -> list[dict[str, object]]:
                    return qbt_files

                def set_location(self, _torrent_hash: str, location: Path) -> None:
                    self.location_calls.append(location)

                def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                    assert not delete_files
                    self.removed = True

            original_rule_for = MODULE.rule_for
            original_verify = MODULE.verify_media_integrity
            original_sleep = MODULE.time.sleep
            MODULE.rule_for = lambda _client, _info, _source: family_rule
            MODULE.verify_media_integrity = MODULE.sha256_file
            MODULE.time.sleep = lambda _seconds: None
            try:
                client = FamilyMattersQbt()
                planned = MODULE.build_plan(client)
                assert len(planned) == 1, planned
                row = planned[0]
                assert row["status"] == "apply" and row["action"] == "move_remove_qbt", row
                assert Path(row["destination_dir"]) == existing, row
                members = json.loads(row["batch_members"])
                assert all(item["source"] == item["destination"] for item in members), members
                applied = MODULE.apply_rows(client, planned)
                assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]
                assert client.removed and client.location_calls == [existing]
                assert all((nested / f"Family Matters S01E{episode:02d}.mkv").is_file() for episode in range(1, 7))
                assert MODULE.verify_rows(client, planned, applied) == 0
            finally:
                MODULE.rule_for = original_rule_for
                MODULE.verify_media_integrity = original_verify
                MODULE.time.sleep = original_sleep
        finally:
            MODULE.existing_season_folders.cache_clear()
            MODULE.manual_alias_rows = original_alias_rows
            for name, value in original_roots.items():
                setattr(MODULE, name, value)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        roots = {
            "ANIME_FINAL": root / "_as",
            "ANIME_STAGING": root / "_as-new",
            "EASTERN_FINAL": root / "_es",
            "EASTERN_STAGING": root / "_es2sort",
            "WESTERN_FINAL": root / "_ws",
        }
        for value in roots.values():
            value.mkdir()
        destination = roots["ANIME_FINAL"] / "Example Show, Reborn Example S01 2024 [12Ew0]"
        destination.mkdir()
        original_roots = {name: getattr(MODULE, name) for name in roots}
        for name, value in roots.items():
            setattr(MODULE, name, value)
        try:
            source = root / "Downloads" / "Example.Show.S01E04.1080p.mkv"
            routed = MODULE.rule_for(None, {"name": source.name}, source)
            assert routed is not None
            assert (routed.root, routed.season, routed.episode, routed.kind) == (
                roots["ANIME_FINAL"], 1, 4, "anime_episode",
            )
            assert routed.display == "Example Show, Reborn Example"
            wrong_season = MODULE.rule_for(
                None, {"name": "Example Show S02E04 1080p"}, source,
            )
            assert wrong_season is None
        finally:
            for name, value in original_roots.items():
                setattr(MODULE, name, value)

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        roots = {
            "ANIME_FINAL": base / "_as",
            "ANIME_STAGING": base / "_as-new",
            "EASTERN_FINAL": base / "_es",
            "EASTERN_STAGING": base / "_es2sort",
            "WESTERN_FINAL": base / "_ws",
        }
        for root in roots.values():
            root.mkdir()
        conan = roots["ANIME_STAGING"] / (
            "Meitantei Conan, Detective Conan, Case Closed S01 "
            "[1060-1061,1067,1158-1223of_w0]=check"
        )
        conan.mkdir()
        (roots["ANIME_FINAL"] / "Detective Conan S01 1996 [42Ew3]").mkdir()
        (roots["ANIME_FINAL"] / "Detective Conan S24 [927-1157of_w0]").mkdir()
        (roots["ANIME_STAGING"] / "Detective Conan vs The Black Organization S01 [9of_w0]").mkdir()
        huo = roots["ANIME_STAGING"] / (
            "Dao of the Bizarre Immortal, Huo Wang, Dao Gui Yi Xian S01 2026 [3of_w0]"
        )
        huo.mkdir()
        for episode in range(1, 4):
            (huo / f"[SubsPlease] Huo Wang - {episode:02d} (480p).mkv").write_bytes(b"episode")
        tensei = roots["ANIME_STAGING"] / (
            "Tensei shita Daiseijo wa, Seijo de Aru Koto wo Hitakakusu, "
            "A Tale of the Secret Saint S01 2026 [12of13Ew0]=check"
        )
        tensei.mkdir()
        original_roots = {name: getattr(MODULE, name) for name in roots}
        for name, root in roots.items():
            setattr(MODULE, name, root)
        MODULE.existing_season_folders.cache_clear()
        try:
            conan_source = roots["ANIME_STAGING"] / (
                "[ASW] Detective Conan - 1224 [1080p HEVC].mkv"
            )
            conan_rule = MODULE.rule_for(None, {"name": conan_source.name}, conan_source)
            assert conan_rule is not None
            assert (conan_rule.season, conan_rule.episode, conan_rule.kind) == (
                1, 1224, "anime_episode",
            )
            conan_target, _, conan_rename, _, conan_merge = MODULE.destination_for(
                conan_rule, conan_source,
            )
            assert conan_target.parent == roots["ANIME_STAGING"]
            assert conan_target.name.endswith("[1060-1061,1067,1158-1224of_w0]=check")
            assert conan_rename == conan
            assert conan_merge == []

            conan_e1224_keeper = conan / "[ASW] Detective Conan - 1224 [1080p HEVC].mkv"
            conan_e1224_keeper.write_bytes(b"verified keeper")
            assert MODULE.episode_files(conan, 1, 1224, conan_rule.aliases) == [conan_e1224_keeper]
            conan_winner, conan_winner_path, conan_losers = MODULE.choose_episode_keeper(
                "SubsPlease", 221_785_482, [conan_e1224_keeper],
                "[SubsPlease] Detective Conan - 1224 (480p).mkv",
            )
            assert (conan_winner, conan_winner_path, conan_losers) == (
                "existing", conan_e1224_keeper, [],
            )

            huo_source = roots["ANIME_STAGING"] / (
                "Dao.of.the.Bizarre.Immortal.S01E04.Ghost.Opera.1080p.mkv"
            )
            huo_rule = MODULE.rule_for(None, {"name": huo_source.name}, huo_source)
            assert huo_rule is not None
            huo_rule = MODULE.expand_manual_rule_aliases(huo_rule)
            abbreviated_huo = huo / "[SubsPlease] Huo Wang - 03 (480p).mkv"
            assert MODULE.episode_key_for_rule(abbreviated_huo, huo_rule) == 3
            assert MODULE.merge_member_matches_rule(abbreviated_huo, huo_rule)
            huo_target, _, _, _, huo_merge = MODULE.destination_for(huo_rule, huo_source)
            assert huo_target.parent == roots["ANIME_STAGING"]
            assert huo_target.name.endswith("[4of_w0]")
            assert huo_merge == []

            romelia_source = roots["ANIME_STAGING"] / "[SubsPlease] Romelia Senki - 12 (480p).mkv"
            romelia_rule = MODULE.rule_for(
                None, {"name": romelia_source.name}, romelia_source,
            )
            assert romelia_rule is not None
            assert (romelia_rule.season, romelia_rule.episode, romelia_rule.total) == (1, 12, 24)

            saint_source = roots["ANIME_STAGING"] / (
                "[SubsPlease] Tensei shita Daiseijo wa, Seijo de Aru Koto wo "
                "Hitakakusu S01E13.mkv"
            )
            saint_rule = MODULE.rule_for(None, {"name": saint_source.name}, saint_source)
            assert saint_rule is not None
            saint_rule = MODULE.expand_manual_rule_aliases(saint_rule)
            saint_target, *_ = MODULE.destination_for(saint_rule, saint_source)
            assert saint_rule.total == 13
            assert saint_target.parent == roots["ANIME_FINAL"]
            assert saint_target.name.endswith("[13Ew0]=check")
        finally:
            MODULE.existing_season_folders.cache_clear()
            for name, root in original_roots.items():
                setattr(MODULE, name, root)

    romelia_source = Path(
        "/media/kyz/sshflashtor/_as-new/[SubsPlease] Romelia Senki - 12 (480p).mkv"
    )
    romelia_rule = MODULE.rule_for(None, {"name": romelia_source.name}, romelia_source)
    assert romelia_rule is not None
    assert (romelia_rule.season, romelia_rule.episode, romelia_rule.total) == (1, 12, 24)

    tensei_source = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "[ASW] Tensei Kizoku, Kantei Skill de Nariagaru - 36 [1080p HEVC].mkv"
    )
    empty_qbt = SingleVideoManifestQbt([])
    tensei_rule = MODULE.rule_for(empty_qbt, {"name": tensei_source.name}, tensei_source)
    assert tensei_rule is not None
    assert (tensei_rule.season, tensei_rule.episode, tensei_rule.total) == (3, 12, 12)
    for number, local in ((25, 1), (36, 12)):
        path = tensei_source.with_name(f"[Judas] Tensei Kizoku - S03E{number}.mkv")
        absolute_rule = MODULE.rule_for(empty_qbt, {"name": path.name}, path)
        assert (absolute_rule.season, absolute_rule.episode, absolute_rule.total) == (3, local, 12)
    assert MODULE.global_anime_episode("Tensei Kizoku - S03E12.mkv") is None
    assert MODULE.global_anime_episode("Tensei Kizoku - S02E25.mkv") is None
    assert MODULE.global_anime_episode("Tensei Kizoku no Isekai Boukenroku S03E25.mkv") is None

    returners_source = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "[ASW] Kikansha no Mahou wa Tokubetsu desu - 23 [1080p HEVC].mkv"
    )
    returners_rule = MODULE.rule_for(empty_qbt, {"name": returners_source.name}, returners_source)
    assert returners_rule is not None
    assert (returners_rule.season, returners_rule.episode, returners_rule.total) == (2, 11, 12)

    mislabeled_absolute_sources = (
        (
            "[ASW] Tensei Kizoku, Kantei Skill de Nariagaru S01E36.mkv",
            (3, 12, 12),
        ),
        (
            "[ASW] Kikansha no Mahou wa Tokubetsu desu S01E23.mkv",
            (2, 11, 12),
        ),
        (
            "[ASW] Chitose-kun wa Ramune Bin no Naka S01E23.mkv",
            (1, 23, 24),
        ),
    )
    for name, expected in mislabeled_absolute_sources:
        mapped_source = Path("/tmp/media-sort-fixture") / name
        mapped_rule = MODULE.rule_for(empty_qbt, {"name": name}, mapped_source)
        assert mapped_rule is not None
        assert (mapped_rule.season, mapped_rule.episode, mapped_rule.total) == expected, mapped_rule

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        anime_final = base / "_as"
        anime_staging = base / "_as-new"
        anime_final.mkdir()
        anime_staging.mkdir()
        cases = (
            (
                "Tensei Kizoku, Kantei Skill de Nariagaru, As a Reincarnated Aristocrat Ill Use My Appraisal Skill to Rise in the World",
                "[ASW] Tensei Kizoku, Kantei Skill de Nariagaru S01E36.mkv",
                3,
                12,
                12,
                "Tensei Kizoku S01 [36-36of_w0]",
            ),
            (
                "Kikansha no Mahou wa Tokubetsu desu, A Returners Magic Should Be Special",
                "[ASW] Kikansha no Mahou wa Tokubetsu desu S01E23.mkv",
                2,
                11,
                12,
                "Kikansha no Mahou wa Tokubetsu desu S01 [23-23of_w0]",
            ),
            (
                "Chitose-kun wa Ramune Bin no Naka, Chitose Is in the Ramune Bottle, Chiramune",
                "[ASW] Chitose-kun wa Ramune Bin no Naka S01E23.mkv",
                1,
                23,
                24,
                "Chiramune S01 [23-23of_w0]",
            ),
        )
        old_roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = anime_final, anime_staging
        MODULE.existing_season_folders.cache_clear()
        try:
            for display, source_name, season, expected_episode, total, alias_name in cases:
                canonical = anime_staging / f"{display} S{season:02d} 2026 [{total}Ew0]"
                canonical.mkdir()
                for episode in range(1, total + 1):
                    (canonical / f"{display} S{season:02d}E{episode:02d}.mkv").write_bytes(b"keeper")
                alias = anime_staging / alias_name
                alias.mkdir()
                source = alias / source_name
                source.write_bytes(b"incoming")
                mapped_rule = MODULE.rule_for(empty_qbt, {"name": source_name}, source)
                assert mapped_rule is not None
                assert (mapped_rule.season, mapped_rule.episode, mapped_rule.total) == (
                    season, expected_episode, total,
                ), mapped_rule
                destination, _, _, _, _ = MODULE.destination_for(mapped_rule, source)
                expected_final = anime_final / canonical.name
                assert destination == expected_final, (source, destination, expected_final)
        finally:
            MODULE.existing_season_folders.cache_clear()
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        anime_final = root / "_as"
        anime_staging = root / "_as-new"
        eastern_final = root / "_es"
        eastern_staging = root / "_es2sort"
        western_final = root / "_ws"
        for directory in (anime_final, anime_staging, eastern_final, eastern_staging, western_final):
            directory.mkdir()
        canonical = anime_staging / (
            "Chitose-kun wa Ramune Bin no Naka, Chitose Is in the Ramune Bottle, "
            "Chiramune S01 2025 [22of_w0]=check"
        )
        canonical.mkdir()
        for episode in range(1, 23):
            (canonical / f"[ASW] Chitose-kun wa Ramune Bin no Naka - {episode:02d}.mkv").write_bytes(b"episode")
        alternate = anime_staging / "Chiramune S01 [23-23of_w0]"
        alternate.mkdir()
        source = alternate / "[Judas] Chiramune - S01E23.mkv"
        source.write_bytes(b"episode 23")

        original_roots = {
            name: getattr(MODULE, name)
            for name in ("ANIME_FINAL", "ANIME_STAGING", "EASTERN_FINAL", "EASTERN_STAGING", "WESTERN_FINAL")
        }
        MODULE.ANIME_FINAL = anime_final
        MODULE.ANIME_STAGING = anime_staging
        MODULE.EASTERN_FINAL = eastern_final
        MODULE.EASTERN_STAGING = eastern_staging
        MODULE.WESTERN_FINAL = western_final
        MODULE.existing_season_folders.cache_clear()
        try:
            chiramune_rule = MODULE.rule_for(None, {"name": source.name}, source)
            assert chiramune_rule is not None
            assert (chiramune_rule.season, chiramune_rule.episode, chiramune_rule.total) == (1, 23, 24)
            destination, _, rename_from, episodes, merge_sources = MODULE.destination_for(chiramune_rule, source)
            assert rename_from == canonical
            assert set(episodes) == set(range(1, 24))
            assert merge_sources == [alternate]
            assert "Chiramune" in destination.name
            assert "23of24Ew0" in destination.name
            try:
                MODULE.destination_for(chiramune_rule, source, additional_episodes={25})
            except ValueError as exc:
                assert "exceeds known season total" in str(exc)
            else:
                raise AssertionError("must not plan impossible episode ranges")
        finally:
            MODULE.existing_season_folders.cache_clear()
            for name, value in original_roots.items():
                setattr(MODULE, name, value)
    basquash_source = Path("/media/kyz/sea8TB/Downloads/[umai]_Basquash!_-_26_[8171A38F].mkv")
    basquash_rule = MODULE.rule_for(None, {"name": basquash_source.name}, basquash_source)
    assert basquash_rule is not None
    assert (basquash_rule.kind, basquash_rule.season, basquash_rule.episode, basquash_rule.total) == (
        "anime_episode", 1, 26, 26,
    )
    assert MODULE.episode_key_for_rule(
        Path("Basquash!, Basukasshu S01 2009 [26Ew0]/バスカッシュ！ 第26話 「フリー」.mkv"),
        basquash_rule,
    ) == 26
    with tempfile.TemporaryDirectory() as temp:
        season_dir = Path(temp)
        compact_release = season_dir / "[SubsPlease] Tougen Anki - Nikko Kegon no Taki-hen - 06 (480p).mkv"
        compact_release.write_bytes(bytes(376))
        assert MODULE.episode_files(season_dir, 2, 6, rule.aliases) == [compact_release]
        assert MODULE.choose_episode_keeper("ASW", 383, [compact_release]) == (
            "existing",
            compact_release,
            [],
        )
        short_alias_release = season_dir / "[SubsPlease] Huo Wang - 03 (480p) [11451F52].mkv"
        short_alias_release.write_bytes(bytes(288))
        assert MODULE.episode_files(
            season_dir, 1, 3,
            ("Dao of the Bizarre Immortal", "Huo Wang", "Dao Gui Yi Xian"),
        ) == [short_alias_release]

    kusuriya_source = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "[ASW] Kusuriya no Hitorigoto - 54 [1080p HEVC][849EB1B5].mkv"
    )
    kusuriya_rule = MODULE.rule_for(None, {"name": kusuriya_source.name}, kusuriya_source)
    assert kusuriya_rule is not None
    assert (kusuriya_rule.season, kusuriya_rule.episode, kusuriya_rule.kind) == (3, 6, "anime_episode")
    assert "The Apothecary Diaries" in kusuriya_rule.aliases
    assert kusuriya_rule.year == 2026
    assert MODULE.parse_episode("[SubsPlease] Kusuriya no Hitorigoto - 54 (480p).mkv", 3) == 6
    assert MODULE.parse_episode("[SubsPlease] Kusuriya no Hitorigoto - 54 (480p).mkv", 1) is None

    merry_berry = Path(
        "/media/kyz/sea8TB/Downloads/"
        "Merry Berry Love S01E10 1080p WEB h264-EDITH.mkv"
    )
    merry_rule = MODULE.rule_for(
        None,
        {"name": "Merry Berry Love S01E10 1080p WEB h264-EDITH"},
        merry_berry,
    )
    assert merry_rule is not None
    assert (merry_rule.kind, merry_rule.season, merry_rule.episode) == ("live_action_episode", 1, 10)
    assert merry_rule.root == Path("/media/kyz/sshglashtor/_es2sort")
    assert (merry_rule.year, merry_rule.total) == (2026, 10)
    assert MODULE.parse_episode("Merry.Berry.Love.EP04.1080p.DSNP.WEB-DL.mkv", 1) == 4
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final_root = base / "_es"
        staging_root = base / "_es2sort"
        old_final, old_staging = MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING
        MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = final_root, staging_root
        try:
            staging_root.mkdir()
            final_root.mkdir()
            existing = staging_root / "Merry Berry Love S01 2026 [2-2,6-7,9of10Ew0]=check"
            existing.mkdir()
            magicstar_episode_4 = existing / "Merry.Berry.Love.EP04.1080p.DSNP.WEB-DL.AAC2.0.H.264-MagicStar.mkv"
            for episode in (1, 2, 3, 4, 5, 6, 7, 9):
                if episode in (1, 3, 4, 5):
                    path = existing / f"Merry.Berry.Love.EP{episode:02d}.1080p.DSNP.WEB-DL.AAC2.0.H.264-MagicStar.mkv"
                else:
                    path = existing / f"Merry.Berry.Love.S01E{episode:02d}.mkv"
                path.write_bytes(bytes(10))
            matches = MODULE.episode_files(existing, 1, 4, ("Merry Berry Love",))
            assert matches == [magicstar_episode_4]
            assert MODULE.choose_episode_keeper("Other", 20, matches) == (
                "existing", magicstar_episode_4, []
            )
            for episode in (8, 10):
                rule = MODULE.Rule(
                    "merry_berry_love", "live_action_episode", staging_root,
                    "Merry Berry Love", ("Merry Berry Love",), 1, episode,
                    year=2026, total=10,
                )
                destination, _, rename_from, _, _ = MODULE.destination_for(rule)
                if rename_from is not None:
                    rename_from.rename(destination)
                else:
                    destination.mkdir(parents=True, exist_ok=True)
                (destination / f"Merry.Berry.Love.S01E{episode:02d}.mkv").write_bytes(b"new")
            final_folders = [path for path in final_root.iterdir() if path.is_dir()]
            assert len(final_folders) == 1
            assert final_folders[0].name == "Merry Berry Love S01 2026 [10Ew0]=check"
            assert not list(staging_root.iterdir())

            gap = staging_root / "Beyond the Bar S01 2025 KOREAN [-3,5-12of12Ew0]=check"
            gap.mkdir()
            for ep in range(1, 13):
                if ep != 4:
                    (gap / f"Beyond.the.Bar.S01E{ep:02d}.mkv").write_bytes(b"episode")
            incoming = gap / "Beyond the Bar S01E04 1080p NF WEB-DL.mkv"
            rule = MODULE.Rule("generic_live_action_episode", "live_action_episode",
                               staging_root, "Beyond the Bar", ("Beyond the Bar",), 1, 4)
            target = MODULE.destination_for(rule, incoming)[0]
            assert target == final_root / "Beyond the Bar S01 2025 KOREAN [12Ew0]=check", target
        finally:
            MODULE.EASTERN_FINAL, MODULE.EASTERN_STAGING = old_final, old_staging

    final_table = Path(
        "/media/kyz/sshglashtor/_es2sort/Final Table S01 2026 KOREAN [1-4,6-12of12Ew0]/"
        "Final Table S01E05 1080p DUAL AMZN WEB-DL x264 EAC3-MiRA.mkv"
    )
    final_table_rule = MODULE.rule_for(
        None,
        {"name": "Final Table S01E05 1080p DUAL AMZN WEB-DL x264 EAC3-MiRA"},
        final_table,
    )
    assert final_table_rule is not None
    assert (final_table_rule.kind, final_table_rule.season, final_table_rule.episode) == (
        "live_action_episode", 1, 5
    )
    assert final_table_rule.root == Path("/media/kyz/sshglashtor/_es2sort")

    sheriff = Path(
        "/media/kyz/sshhlashtor/_ws2sort/Sheriff.Country.S01.ITA.ENG/"
        "Sheriff.Country.1x01.Pilota.ITA.ENG.1080p.DLMux.AAC.x265-Pir8.mkv"
    )
    sheriff_rule = MODULE.rule_for(
        None,
        {"name": "Sheriff Country - S01 (2025-2026) 1080p DLMux x265 ita eng AAC Sub ita eng[Pir8]"},
        sheriff,
    )
    assert sheriff_rule is not None
    assert (sheriff_rule.kind, sheriff_rule.season, sheriff_rule.episode) == ("live_action_episode", 1, 1)
    assert sheriff_rule.root == Path("/media/kyz/sshhlashtor/_ws2sort")

    for misplaced_bucket, expected_root in (
        ("_ws", Path("/media/kyz/sshhlashtor/_ws")),
        ("_ws2sort", Path("/media/kyz/sshhlashtor/_ws2sort")),
        ("_w2sort", Path("/media/kyz/sshhlashtor/_ws2sort")),
    ):
        misplaced_western_source = Path(
            f"/media/kyz/sshflashtor/{misplaced_bucket}/Western Route Regression S01/"
            "Western.Route.Regression.S01E01.mkv"
        )
        misplaced_western_rule = MODULE.rule_for(
            None,
            {"name": "Western Route Regression S01E01 1080p"},
            misplaced_western_source,
        )
        assert misplaced_western_rule is not None, misplaced_bucket
        assert (
            misplaced_western_rule.kind,
            misplaced_western_rule.season,
            misplaced_western_rule.episode,
        ) == ("live_action_episode", 1, 1), misplaced_western_rule
        assert misplaced_western_rule.root == expected_root, (misplaced_bucket, misplaced_western_rule)

    lets_make_a_deal = Path(
        "/media/kyz/Sea8TBG/Downloads/_ws2sort/"
        "Lets.Make.A.Deal.2026.12.15.720p.HEVC.x265-MeGusta[EZTVx.to].mkv"
    )
    deal_rule = MODULE.rule_for(
        None,
        {"name": "Lets Make A Deal 2026 12 15 720p HEVC x265-MeGusta"},
        lets_make_a_deal,
    )
    assert deal_rule is not None
    assert (deal_rule.kind, deal_rule.season, deal_rule.episode) == ("live_action_episode", 18, 60)
    assert deal_rule.root == Path("/media/kyz/sshhlashtor/_ws2sort")
    assert deal_rule.year == 2026

    superman_source = Path(
        "/media/kyz/sshhlashtor/_ws2sort/Superman and Lois S01 (2021- 360p re-webrip)/"
        "Superman and Lois S01E01 Pilot.mp4"
    )
    superman_rule = MODULE.rule_for(
        None,
        {"name": "DC Superman and Lois Season 1 - threesixtyp"},
        superman_source,
    )
    assert superman_rule is not None
    assert (superman_rule.key, superman_rule.season, superman_rule.episode, superman_rule.total) == (
        "superman_and_lois", 1, 1, 15,
    )
    assert superman_rule.display == "Superman & Lois"
    assert superman_rule.year == 2021
    assert superman_rule.root == Path("/media/kyz/sshhlashtor/_ws2sort")

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        large = root / "Lets.Make.A.Deal.2026.12.15.1080p.HEVC.x265-MeGusta.mkv"
        small = root / "Lets.Make.A.Deal.2026.12.15.720p.HEVC.x265-MeGusta.mkv"
        large.write_bytes(bytes(100))
        small.write_bytes(bytes(40))
        duplicate_infos = [
            ({"hash": "large", "name": "Lets Make A Deal 2026 12 15 1080p HEVC x265-MeGusta"}, large),
            ({"hash": "small", "name": "Lets Make A Deal 2026 12 15 720p HEVC x265-MeGusta"}, small),
        ]
        original_integrity_check = MODULE.verify_media_integrity
        original_pass = MODULE.planner_keeper_pass
        original_english_status = MODULE.english_subtitle_status
        try:
            MODULE.english_subtitle_status = lambda _path, **kwargs: True
            verification_calls: list[Path] = []

            def record_playable(path: Path) -> bool:
                verification_calls.append(path)
                return True

            MODULE.planner_keeper_pass = record_playable
            assert MODULE.qbt_episode_duplicate_losers(duplicate_infos) == {"large": small}
            assert verification_calls == [small]

            verification_calls.clear()
            def reject_smallest(path: Path) -> bool:
                verification_calls.append(path)
                if path == small:
                    return False
                return True

            MODULE.planner_keeper_pass = reject_smallest
            assert MODULE.qbt_episode_duplicate_losers(duplicate_infos) == {"small": large}
            assert verification_calls == [small, large]

            physical_keeper = root / "[SubsPlease] Shared Story - 14 (480p).mkv"
            qbt_alias = root / "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY.mkv"
            physical_keeper.write_bytes(bytes(100))
            qbt_alias.symlink_to(physical_keeper)
            same_file_infos = [
                ({"hash": "qbt-symlink", "name": qbt_alias.name}, qbt_alias),
                ({"hash": "library-keeper", "name": physical_keeper.name}, physical_keeper),
            ]
            MODULE.verify_media_integrity = lambda _path, **_kwargs: "playable"
            MODULE.planner_keeper_pass = lambda _path: True
            same_file_rule_for = MODULE.rule_for
            try:
                MODULE.rule_for = lambda _client, _info, _path: MODULE.Rule(
                    "same-episode", "live_action_episode", root,
                    "All New Traffic Cops", ("All New Traffic Cops",), 13, 14,
                )
                assert MODULE.qbt_episode_duplicate_losers(same_file_infos) == {}
            finally:
                MODULE.rule_for = same_file_rule_for

            apply_source = root / "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY.mkv"
            apply_keeper = root / "[SubsPlease] All New Traffic Cops - 14 (480p).mkv"
            apply_source.write_bytes(bytes(100))
            apply_keeper.symlink_to(apply_source)

            class SameFileQbt:
                def __init__(self) -> None:
                    self.info_row: dict[str, object] | None = {
                        "hash": "same-physical-file",
                        "name": apply_source.name,
                        "progress": 1,
                        "amount_left": 0,
                        "content_path": str(apply_source),
                        "save_path": str(root),
                    }

                def info(self) -> list[dict[str, object]]:
                    return [self.info_row] if self.info_row else []

                @staticmethod
                def files(_torrent_hash: str) -> list[dict[str, object]]:
                    return [{"name": apply_source.name, "size": 100, "priority": 1}]

                def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                    assert delete_files is False
                    self.info_row = None

            same_file_row = {
                "hash": "same-physical-file",
                "status": "apply",
                "action": "delete_qbt_duplicate",
                "qbt_name": apply_source.name,
                "source": str(apply_source),
                "source_size": "100",
                "cleanup_path": str(apply_keeper),
                "cleanup_size": "100",
                "cleanup_extras": "[]",
            }
            same_file_client = SameFileQbt()
            same_file_results = MODULE.apply_rows(same_file_client, [same_file_row])
            assert same_file_results[0]["result"] == "removed_qbt_record_retained_file", same_file_results
            assert apply_source.is_file() and apply_keeper.is_file()
            assert MODULE.verify_rows(same_file_client, [same_file_row], same_file_results) == 0

            standard = root / "My.Girlfriends.Friend.S01E01.1080p.UNCENSORED.ToonsHub.mkv"
            repack = root / "My.Girlfriends.Friend.S01E01.REPACK.1080p.UNCENSORED.ToonsHub.mkv"
            standard.write_bytes(bytes(100))
            repack.write_bytes(bytes(101))
            revision_infos = [
                ({"hash": "standard", "name": standard.name}, standard),
                ({"hash": "repack", "name": repack.name}, repack),
            ]
            MODULE.planner_keeper_pass = lambda _path: "playable"
            assert MODULE.qbt_episode_duplicate_losers(revision_infos) == {"standard": repack}
            repack.write_bytes(bytes(111))
            assert MODULE.qbt_episode_duplicate_losers(revision_infos) == {"repack": standard}

            cross_group_files = [
                root / "[SubsPlease] Sample Series - 01 (480p).mkv",
                root / "[ASW] Sample Series - 01 [1080p].mkv",
                root / "Sample Series S01E01 720p HEVC x265-MeGusta.mkv",
            ]
            for path, size in zip(cross_group_files, (200, 250, 100)):
                path.write_bytes(bytes(size))
            cross_group_infos = [
                ({"hash": "subsplease", "name": cross_group_files[0].name}, cross_group_files[0]),
                ({"hash": "asw", "name": cross_group_files[1].name}, cross_group_files[1]),
                ({"hash": "megusta", "name": cross_group_files[2].name}, cross_group_files[2]),
            ]
            original_rule_for = MODULE.rule_for
            original_destination_for = MODULE.destination_for
            try:
                MODULE.rule_for = lambda _client, _info, _path: MODULE.Rule(
                    "same-episode", "anime_episode", root, "Sample Series", ("Sample Series",), 1, 1
                )
                MODULE.planner_keeper_pass = lambda _path: "playable"
                assert MODULE.qbt_episode_duplicate_losers(cross_group_infos) == {
                    "asw": cross_group_files[0],
                    "megusta": cross_group_files[0],
                }

                unknown_group_files = [
                    root / "Sample Series S01E02 1080p.mkv",
                    root / "Sample Series S01E02 720p.mkv",
                ]
                for path, size in zip(unknown_group_files, (250, 100)):
                    path.write_bytes(bytes(size))
                unknown_group_infos = [
                    ({"hash": "unknown-large", "name": unknown_group_files[0].name}, unknown_group_files[0]),
                    ({"hash": "unknown-small", "name": unknown_group_files[1].name}, unknown_group_files[1]),
                ]
                verification_calls.clear()
                MODULE.planner_keeper_pass = record_playable
                assert MODULE.qbt_episode_duplicate_losers(unknown_group_infos) == {
                    "unknown-large": unknown_group_files[1],
                }
                assert verification_calls == unknown_group_files

                short_judas = root / "[Judas] Sekamajo - S01E12.mkv"
                preferred_asw = root / "[ASW] Sekai Saikyou no Majo - 12 [1080p].mkv"
                short_judas.write_bytes(bytes(200))
                preferred_asw.write_bytes(bytes(250))
                sekamajo_infos = [
                    ({"hash": "short-judas", "name": short_judas.name}, short_judas),
                    ({"hash": "preferred-asw", "name": preferred_asw.name}, preferred_asw),
                ]
                MODULE.rule_for = lambda _client, _info, _path: MODULE.Rule(
                    "sekamajo_s01", "anime_episode", root,
                    "The World's Strongest Witch, Sekai Saikyou no Majo, Sekamajo",
                    ("The World's Strongest Witch", "Sekai Saikyou no Majo, Hajimemashita", "Sekamajo"),
                    1, 12, year=2026,
                )
                assert MODULE.qbt_episode_duplicate_losers(sekamajo_infos) == {
                    "short-judas": preferred_asw,
                }

                unrelated_files = [
                    root / "[SubsPlease] Alpha Story - 01.mkv",
                    root / "[SubsPlease] Beta Story - 01.mkv",
                ]
                for path in unrelated_files:
                    path.write_bytes(bytes(100))
                unrelated_infos = [
                    ({"hash": "alpha", "name": unrelated_files[0].name}, unrelated_files[0]),
                    ({"hash": "beta", "name": unrelated_files[1].name}, unrelated_files[1]),
                ]

                def distinct_title_rules(_client, _info, path):
                    title = "Alpha Story" if "Alpha" in path.name else "Beta Story"
                    return MODULE.Rule("generic-key", "anime_episode", root, title, (title,), 1, 1)

                MODULE.rule_for = distinct_title_rules
                assert MODULE.qbt_episode_duplicate_losers(unrelated_infos) == {}

                route_files = [
                    root / "[ToonsHub] Alpha Story S01E03.mkv",
                    root / "[ToonsHub] Beta Story S01E03.mkv",
                ]
                route_files[0].write_bytes(bytes(100))
                route_files[1].write_bytes(bytes(200))
                route_infos = [
                    ({"hash": "route-small", "name": route_files[0].name}, route_files[0]),
                    ({"hash": "route-large", "name": route_files[1].name}, route_files[1]),
                ]

                def route_identity_rules(_client, _info, path):
                    title = "Alpha Story" if "Alpha" in path.name else "Beta Story"
                    return MODULE.Rule("route-key", "anime_episode", root, title, (title,), 1, 3)

                MODULE.rule_for = route_identity_rules
                MODULE.destination_for = lambda _rule, _source: (
                    root / "Canonical Shared S01 [3-3of_w0]",
                    root / "Canonical Shared S01 [3-3of_w0]",
                    None,
                    set(),
                    [],
                )
                assert MODULE.qbt_episode_duplicate_losers(route_infos) == {
                    "route-large": route_files[0],
                }
                MODULE.destination_for = original_destination_for

                edition_files = [
                    root / "[Ironclad] Sample Series S01E01.mkv",
                    root / "[ASW] Sample Series S01E01 CENSORED.mkv",
                ]
                for path in edition_files:
                    path.write_bytes(bytes(100))
                edition_infos = [
                    ({"hash": "uncensored", "name": "[Ironclad] Sample Series S01E01 (UNCENSORED)"}, edition_files[0]),
                    ({"hash": "censored", "name": edition_files[1].name}, edition_files[1]),
                ]
                MODULE.rule_for = lambda _client, _info, _path: MODULE.Rule(
                    "same-episode", "anime_episode", root, "Sample Series", ("Sample Series",), 1, 1
                )
                assert MODULE.qbt_episode_duplicate_losers(edition_infos) == {
                    "censored": edition_files[0],
                }

                retained_uncensored = root / (
                    "[Ironclad] Dark Summoner to Dekiteiru - S01E12 [WEB.1080p.AV1].mkv"
                )
                retained_uncensored.write_bytes(bytes(100))
                source_name = "[SubsPlease] Dark Summoner to Dekiteiru - 12 (480p) [A8C75215].mkv"
                winner, winner_path, losers = MODULE.choose_episode_keeper(
                    "SubsPlease", 90, [retained_uncensored], source_name
                )
                assert MODULE.release_edition_status(
                    f"{retained_uncensored.name} {retained_uncensored.parent.name}"
                ) == "uncensored"
                assert (winner, winner_path, losers) == ("existing", retained_uncensored, [])

                ambiguous_files = [
                    root / "[Ironclad] Sample Series S01E02.mkv",
                    root / "[ASW] Sample Series S01E02.mkv",
                ]
                for path in ambiguous_files:
                    path.write_bytes(bytes(100))
                ambiguous_infos = [
                    ({"hash": "uncensored-2", "name": "[Ironclad] Sample Series S01E02 (UNCENSORED)"}, ambiguous_files[0]),
                    ({"hash": "unknown-2", "name": ambiguous_files[1].name}, ambiguous_files[1]),
                ]
                MODULE.rule_for = lambda _client, _info, _path: MODULE.Rule(
                    "same-episode", "anime_episode", root, "Sample Series", ("Sample Series",), 1, 2
                )
                assert MODULE.qbt_episode_duplicate_losers(ambiguous_infos) == {
                    "unknown-2": ambiguous_files[0],
                }
            finally:
                MODULE.rule_for = original_rule_for
        finally:
            MODULE.planner_keeper_pass = original_pass
            MODULE.verify_media_integrity = original_integrity_check
            MODULE.english_subtitle_status = original_english_status

    occultic = Path(
        "/media/kyz/sea8TB/Downloads/Occultic;Nine/"
        "[HorribleSubs] Occultic;Nine - 11 [720p].mkv"
    )
    occultic_rule = MODULE.rule_for(
        None, {"name": "[HorribleSubs] Occultic;Nine Batch torrent [720p]"}, occultic
    )
    assert occultic_rule is not None
    assert (occultic_rule.kind, occultic_rule.season, occultic_rule.episode) == ("anime_episode", 1, 11)
    assert occultic_rule.total == 12

    class OcculticBatchQbt:
        @staticmethod
        def files(_torrent_hash: str) -> list[dict[str, object]]:
            return [
                {
                    "name": f"Occultic;Nine/[HorribleSubs] Occultic;Nine - {episode:02d} [720p].mkv",
                    "size": 100,
                    "priority": 1,
                }
                for episode in range(1, 13)
            ]

    occultic_batch_rule = MODULE.rule_for(
        OcculticBatchQbt(),
        {"hash": "occultic-batch", "name": "[HorribleSubs] Occultic;Nine Batch torrent [720p]"},
        occultic,
    )
    assert occultic_batch_rule is not None
    assert (occultic_batch_rule.kind, occultic_batch_rule.season, occultic_batch_rule.episode) == (
        "anime_batch", 1, 12
    )
    assert occultic_batch_rule.total == 12

    zoku_entries = [
        {
            "name": (
                "Zoku Sayonara Zetsubou Sensei/"
                f"[celery] Zoku Sayonara Zetsubou Sensei - E{episode:02d} BD 1080p.mkv"
            ),
            "size": 100,
            "priority": 1,
        }
        for episode in range(1, 14)
    ]

    class ZokuBatchQbt:
        @staticmethod
        def files(_torrent_hash: str) -> list[dict[str, object]]:
            return zoku_entries

    zoku_source = Path(
        "/media/kyz/sshflashtor/_as-new/Sayonara Zetsubou Sensei, "
        "Zoku Sayonara Zetsubou Sensei S02 2008=check/"
        "Zoku Sayonara Zetsubou Sensei/"
        "[celery] Zoku Sayonara Zetsubou Sensei - E01 BD 1080p.mkv"
    )
    zoku_rule = MODULE.rule_for(
        ZokuBatchQbt(),
        {"hash": "zoku-sayonara-s02", "name": "[celery] Zoku Sayonara Zetsubou Sensei (S02)"},
        zoku_source,
    )
    assert zoku_rule is not None
    assert (
        zoku_rule.key,
        zoku_rule.kind,
        zoku_rule.season,
        zoku_rule.episode,
        zoku_rule.total,
        zoku_rule.root,
    ) == ("zoku_sayonara_zetsubou_sensei_s02", "anime_batch", 2, 13, 13, MODULE.ANIME_FINAL)
    assert zoku_rule.aliases == (
        "Sayonara, Zetsubou-Sensei",
        "Zoku Sayonara Zetsubou Sensei",
    )
    original_matching_dirs = MODULE.matching_dirs
    MODULE.matching_dirs = lambda *_args, **__: []
    try:
        zoku_destination = MODULE.destination_for(zoku_rule, zoku_source)[0]
    finally:
        MODULE.matching_dirs = original_matching_dirs
    assert zoku_destination == MODULE.ANIME_FINAL / (
        "Sayonara, Zetsubou-Sensei, Zoku Sayonara Zetsubou Sensei S02 2008 [13Ew0]"
    )
    assert [MODULE.episode_key_for_rule(Path(str(entry["name"])), zoku_rule) for entry in zoku_entries] == list(
        range(1, 14)
    )

    zan_entries = [
        {
            "name": (
                "[gg] Zan Sayonara Zetsubou sensei - 01-13 Batch/"
                f"[gg] Zan Sayonara Zetsubou sensei - {episode:02d}"
                f"{'v2' if episode == 6 else ''} [{episode:08X}].mkv"
            ),
            "size": 100,
            "priority": 1,
        }
        for episode in range(1, 14)
    ]

    class ZanBatchQbt:
        @staticmethod
        def files(_torrent_hash: str) -> list[dict[str, object]]:
            return zan_entries

    zan_source = Path(
        "/media/kyz/sshflashtor/_as-new/Sayonara Zetsubou Sensei, "
        "Zan Sayonara Zetsubou Sensei S03 2009=check/"
        "[gg] Zan Sayonara Zetsubou sensei - 01-13 Batch/"
        "[gg] Zan Sayonara Zetsubou sensei - 01 [00000001].mkv"
    )
    zan_rule = MODULE.rule_for(
        ZanBatchQbt(),
        {"hash": "zan-sayonara-s03", "name": "[gg] Zan Sayonara Zetsubou sensei - 01-13 Batch"},
        zan_source,
    )
    assert zan_rule is not None
    assert (
        zan_rule.key,
        zan_rule.kind,
        zan_rule.season,
        zan_rule.episode,
        zan_rule.year,
        zan_rule.total,
        zan_rule.root,
    ) == (
        "zan_sayonara_zetsubou_sensei_s03",
        "anime_batch",
        3,
        13,
        2009,
        13,
        MODULE.ANIME_FINAL,
    )
    assert zan_rule.aliases == ("Sayonara Zetsubou Sensei", "Zan Sayonara Zetsubou Sensei")
    assert [MODULE.episode_key_for_rule(Path(str(entry["name"])), zan_rule) for entry in zan_entries] == list(
        range(1, 14)
    )
    original_matching_dirs = MODULE.matching_dirs
    MODULE.matching_dirs = lambda *_args, **__: []
    try:
        zan_destination = MODULE.destination_for(zan_rule, zan_source)[0]
    finally:
        MODULE.matching_dirs = original_matching_dirs
    assert zan_destination == MODULE.ANIME_FINAL / (
        "Sayonara Zetsubou Sensei, Zan Sayonara Zetsubou Sensei S03 2009 [13Ew0]"
    )

    sora_entries = [
        {
            "name": (
                "[Coalgirls]_Sora_wo_Kakeru_Shoujo_(1280x720_Blu-Ray_FLAC)/"
                f"[Coalgirls]_Sora_wo_Kakeru_Shoujo_{episode:02d}_"
                f"(1280x720_Blu-Ray_FLAC)_[{episode:08X}].mkv"
            ),
            "size": 100,
            "priority": 1,
        }
        for episode in range(1, 27)
    ]
    sora_entries.extend(
        {
            "name": (
                "[Coalgirls]_Sora_wo_Kakeru_Shoujo_(1280x720_Blu-Ray_FLAC)/"
                f"[Coalgirls]_Sora_wo_Kakeru_Shoujo_{extra}_"
                f"(1280x720_Blu-Ray_FLAC)_[{index:08X}].mkv"
            ),
            "size": 100,
            "priority": 1,
        }
        for index, extra in enumerate(("ED1", "ED2", "OP1", "OP2"), start=27)
    )

    class SoraBatchQbt:
        @staticmethod
        def files(_torrent_hash: str) -> list[dict[str, object]]:
            return sora_entries

    sora_source = Path(
        "/media/kyz/sshflashtor/_as-new/The Girl Who Leapt Through Space, "
        "Sora wo Kakeru Shoujo S01 2009=check/"
        "[Coalgirls]_Sora_wo_Kakeru_Shoujo_(1280x720_Blu-Ray_FLAC)/"
        "[Coalgirls]_Sora_wo_Kakeru_Shoujo_01_(1280x720_Blu-Ray_FLAC)_[00000001].mkv"
    )
    sora_rule = MODULE.rule_for(
        SoraBatchQbt(),
        {"hash": "sora-batch", "name": "[Coalgirls]_Sora_wo_Kakeru_Shoujo_(1280x720_Blu-Ray_FLAC)"},
        sora_source,
    )
    assert sora_rule is not None
    assert (
        sora_rule.key,
        sora_rule.kind,
        sora_rule.season,
        sora_rule.episode,
        sora_rule.year,
        sora_rule.total,
        sora_rule.root,
    ) == (
        "the_girl_who_leapt_through_space_s01",
        "anime_batch",
        1,
        26,
        2009,
        26,
        MODULE.ANIME_FINAL,
    )
    assert sora_rule.aliases == ("The Girl Who Leapt Through Space", "Sora wo Kakeru Shoujo")
    assert [MODULE.episode_key_for_rule(Path(str(entry["name"])), sora_rule) for entry in sora_entries] == [
        *range(1, 27), None, None, None, None,
    ]
    original_matching_dirs = MODULE.matching_dirs
    MODULE.matching_dirs = lambda _root, aliases, _season, **__: (
        [sora_source.parents[1]] if aliases == sora_rule.aliases else []
    )
    try:
        sora_destination = MODULE.destination_for(sora_rule, sora_source)[0]
    finally:
        MODULE.matching_dirs = original_matching_dirs
    assert sora_destination == MODULE.ANIME_FINAL / (
        "The Girl Who Leapt Through Space, Sora wo Kakeru Shoujo S01 2009 [26Ew0]"
    )

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        save = base / "Occultic;Nine S01 [11-11of12Ew0]"
        content = save / "Occultic;Nine"
        content.mkdir(parents=True)
        entries = []
        for episode in range(1, 13):
            name = f"Occultic;Nine/[HorribleSubs] Occultic;Nine - {episode:02d} [720p].mkv"
            path = save / name
            path.write_bytes(bytes([episode]))
            entries.append({"name": name, "size": 1, "priority": 1})
        entries.append({"name": "Occultic;Nine/sample.mkv", "size": 0, "priority": 0})

        class OcculticManifestQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

        target = base / "Occultic;Nine S01 [12Ew0]"
        manifest = MODULE.qbt_batch_manifest(
            OcculticManifestQbt(),
            {"hash": "occultic-batch", "save_path": str(save), "content_path": str(content)},
            target,
        )
        assert len(manifest) == 12
        assert manifest[0]["source"] == str(content / "[HorribleSubs] Occultic;Nine - 01 [720p].mkv")
        assert manifest[0]["destination"] == str(
            target / "Occultic;Nine/[HorribleSubs] Occultic;Nine - 01 [720p].mkv"
        )
        extra = content / "bonus.srt"
        extra.write_bytes(b"keep")
        assert not MODULE.plain_batch_wrapper(manifest, target)
        extra.unlink()
        assert MODULE.plain_batch_wrapper(manifest, target)
        cover = content / "folder.jpg"
        cover.write_bytes(b"art")
        info = {"hash": "occultic-batch", "save_path": str(save), "content_path": str(content)}

        def covered():
            return MODULE.batch_with_cover(OcculticManifestQbt(), info, manifest, target)

        assert not MODULE.plain_batch_wrapper(covered(), target)
        entries.append({"name": "Occultic;Nine/folder.jpg", "size": 3, "priority": 1, "progress": 1})
        assert MODULE.plain_batch_wrapper(covered(), target)
        assert covered()[-1] == dict(name="Occultic;Nine/folder.jpg", source=str(cover),
                                    destination=str(target / "Occultic;Nine/folder.jpg"), size=3)
        assert len(manifest) == 12
        for field, value in (("priority", 0), ("progress", 0.5), ("size", 4)):
            original = entries[-1][field]
            entries[-1][field] = value
            assert not MODULE.plain_batch_wrapper(covered(), target)
            entries[-1][field] = original
        cover.unlink()
        cover.symlink_to(content / Path(manifest[0]["name"]).name)
        assert not MODULE.plain_batch_wrapper(covered(), target)
        cover.unlink()
        entries.pop()
        release = "Ladies versus Butlers! [Season 1 + Specials + Extras] [Uncensored] [Dual Audio-EngSubs]"
        specials = save / release / "Specials"
        specials.mkdir(parents=True)
        selected = []
        for i in range(1, 7):
            sp = specials / f"[DiabloTripleA] Ladies versus Butlers! - S00SP{i:02d}.mkv"
            sp.write_bytes(bytes([i]))
            selected.append(dict(name=str(sp.relative_to(save)), source=str(sp), size=1))
        sp_target = base / "Ladies versus Butlers! Specials [6Ew0]=unc"
        assert MODULE.reviewed_specials_wrapper(selected, sp_target)
        assert not MODULE.reviewed_specials_wrapper(selected[:-1], sp_target)
        assert not MODULE.reviewed_specials_wrapper(selected, target)
        sp_target.mkdir()
        assert not MODULE.reviewed_specials_wrapper(selected, sp_target)
        (specials.parent / "Extras").mkdir()
        sp_target.rmdir()
        assert not MODULE.reviewed_specials_wrapper(selected, sp_target)
        (specials.parent / "Extras").rmdir()
        sp_target.mkdir()
        specials.parent.rename(sp_target / release)

        class Detached:
            def info(self, *args):
                return []

        class LocalPins:
            def resolve(self, path):
                return path

            def recheck(self):
                pass

        keepers = [dict(origin="qbt", path=str(sp_target / m["name"]), size=1) for m in selected]
        assert MODULE.flatten_mixed_qbt_keepers(
            Detached(), sp_target, keepers, "specials", pins=LocalPins(), nested_specials=True,
        ) == 6
        assert set(sp_target.iterdir()) == {sp_target / Path(m["name"]).name for m in selected}
        for member in manifest:
            member["flat_destination"] = str(target / Path(member["name"]).name)

        old_verify = MODULE.verify_media_integrity
        old_sha256 = MODULE.sha256_file
        integrity_calls: list[Path] = []
        hash_calls: list[Path] = []

        def fake_integrity_check(path: Path) -> str:
            integrity_calls.append(Path(path))
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()

        MODULE.verify_media_integrity = fake_integrity_check
        MODULE.sha256_file = lambda path: hash_calls.append(Path(path)) or old_sha256(Path(path))

        class MovingOcculticQbt:
            def __init__(self) -> None:
                self.info_row: dict[str, object] | None = {
                    "hash": "occultic-batch",
                    "name": "[HorribleSubs] Occultic;Nine Batch torrent [720p]",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(save),
                    "content_path": str(content),
                }

            def info(self) -> list[dict[str, object]]:
                return [self.info_row] if self.info_row else []

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return entries

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                current_content = Path(str(self.info_row["content_path"]))
                moved_content = location / current_content.name
                current_content.rename(moved_content)
                self.info_row["save_path"] = str(location)
                self.info_row["content_path"] = str(moved_content)

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.info_row = None

        try:
            moving_qbt = MovingOcculticQbt()
            batch_row = {
                "hash": "occultic-batch",
                "qbt_name": "Occultic;Nine batch",
                "destination_dir": str(target),
                "batch_members": json.dumps(manifest),
            }
            with patch.object(MODULE, "PinnedPaths") as guard:
                pins = guard.return_value.__enter__.return_value
                pins.resolve.side_effect = lambda path: path
                receipts = MODULE.apply_qbt_batch_move(
                    moving_qbt, batch_row, dict(moving_qbt.info_row)
                )
                guard.assert_called_once_with([target], write=True)
                assert pins.recheck.call_count >= len(manifest)
            assert len(receipts) == 12
            assert integrity_calls == [], "routine qB batch moves must not full-decode videos"
            assert hash_calls == [], "qB-verified routine batch moves must not rehash every media file"
            assert all(not receipt["sha256"] for receipt in receipts)
            assert not moving_qbt.info()
            assert not save.exists()
            assert not (target / content.name).exists()
            assert [r["destination"] for r in receipts] == [m["flat_destination"] for m in manifest]
            assert all(Path(r["destination"]).is_file() for r in receipts)
            verify_row = {
                **batch_row,
                "status": "apply",
                "action": "move_remove_qbt",
                "source": manifest[0]["source"],
                "destination": manifest[0]["destination"],
            }
            result_row = {
                "hash": "occultic-batch",
                "result": "moved_and_qbt_removed",
                "member_receipts": json.dumps(receipts),
            }
            assert MODULE.verify_rows(moving_qbt, [verify_row], [result_row]) == 0
            receipts[0]["destination"] = receipts[1]["destination"]
            result_row["member_receipts"] = json.dumps(receipts)
            assert MODULE.verify_rows(moving_qbt, [verify_row], [result_row]) == 1
        finally:
            MODULE.verify_media_integrity = old_verify
            MODULE.sha256_file = old_sha256

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        actual = root / "Reincarnation no Kaben, Petals of Reincarnation S01 [13Ew0]"
        unrelated = root / "Rakudai Kenja no Gakuin Musou (From Overshadowed to Overpowered) S01 [12Ew0]"
        actual.mkdir()
        unrelated.mkdir()
        matched = MODULE.matching_dirs(
            root,
            ("Reincarnation no Kaben", "Petals of Reincarnation", "Reincarnation"),
            1,
        )
        assert matched == [actual]

    i_want_rule = MODULE.Rule(
        "i_want_to_end_this_love_game",
        "anime_episode",
        MODULE.ANIME_STAGING,
        "I Want to End This Love Game",
        ("I Want to End This Love Game",),
        1,
        1,
    )
    old_manual_alias_rows = MODULE.manual_alias_rows
    MODULE.manual_alias_rows = lambda: [
        {
            "alias": alias,
            "canonical_title": "Aishiteru Game wo Owarasetai, I Want to End This Love Game",
            "season": "1",
            "mapping_type": "alias_append",
            "active": "yes",
        }
        for alias in (
            "I Want to End this Love Game",
            "Aishiteru Game wo Owarasetai",
            "Aishiteru Game",
        )
    ]
    try:
        i_want_rule = MODULE.expand_manual_rule_aliases(i_want_rule)
    finally:
        MODULE.manual_alias_rows = old_manual_alias_rows
    judas_i_want = Path("[Judas] Aishiteru Game - S01E01v2.mkv")
    assert MODULE.merge_member_matches_rule(judas_i_want, i_want_rule)

    bel_ami_source = Path(
        "/media/kyz/sshglashtor/_w2012/Bel Ami 2012 [w0]/"
        "Bel Ami - Storia di un seduttore (2012).720p.h264.ita.eng.sub.NUita.eng-MIRCrew/"
        "Bel Ami - Storia di un seduttore (2012).720p.h264.ita.eng.sub.ita.eng-MIRCrew.mkv"
    )
    bel_ami_rule = MODULE.rule_for(
        None,
        {"name": "Bel Ami - Storia di un seduttore (2012).720p.H264.ita.eng.Ac3-5."},
        bel_ami_source,
    )
    assert bel_ami_rule is not None
    assert bel_ami_rule.kind == "western_movie_existing"
    assert bel_ami_rule.root == Path("/media/kyz/sshglashtor/_w2012/Bel Ami 2012 [w0]")

    through_the_fire_source = Path(
        "/media/kyz/sshglashtor/_w2018/Through the Fire, Sauver ou Peril 2018 FRENCH [w0]=raw/"
        "Through The Fire 2018 720p BluRay x264 Ganool/"
        "Through The Fire 2018 720p BluRay x264 Ganool.mkv"
    )
    through_the_fire_rule = MODULE.rule_for(
        None,
        {"name": "Through The Fire 2018 720p BluRay x264 Ganool"},
        through_the_fire_source,
    )
    assert through_the_fire_rule is not None
    assert through_the_fire_rule.kind == "western_movie_existing"
    assert through_the_fire_rule.root == Path(
        "/media/kyz/sshglashtor/_w2018/Through the Fire, Sauver ou Peril 2018 FRENCH [w0]=raw"
    )

    fortress_source = Path(
        "/media/kyz/sshglashtor/_w199x/Fortress 1992 [w0]/"
        "Fortress.1992.UNRATED.720p.BluRay.999MB.HQ.x265.10bit-GalaxyRG[TGx]/"
        "Fortress.1992.UNRATED.720p.BluRay.999MB.HQ.x265.10bit-GalaxyRG.mkv"
    )
    fortress_rule = MODULE.rule_for(
        None,
        {"name": "Fortress.1992.UNRATED.720p.BluRay.999MB.x265.10bit-GalaxyRG"},
        fortress_source,
    )
    assert fortress_rule is not None
    assert fortress_rule.kind == "western_movie_existing"
    assert fortress_rule.root == Path("/media/kyz/sshglashtor/_w199x/Fortress 1992 [w0]")

    ebenezer_source = Path("/media/kyz/Sea8TBG/Downloads/Ebenezer.2026.webrip.360p.mp4")
    ebenezer_rule = MODULE.rule_for(
        None,
        {"name": "Ebenezer.2026.HC.WEBRip.EN-CinemaCity"},
        ebenezer_source,
    )
    assert ebenezer_rule is not None
    assert ebenezer_rule.kind == "western_movie_existing"
    assert ebenezer_rule.root == Path(
        "/media/kyz/sshglashtor/_w2026/Ebenezer 2026 [w0]"
    )

    contextual_rule = MODULE.Rule(
        "contextual_anime_s01",
        "anime_episode",
        MODULE.ANIME_STAGING,
        "My Girlfriends Friend",
        ("My Girlfriends Friend", "Kanotomo"),
        1,
        4,
    )
    contextual_folder = Path("My Girlfriends Friend S01 2026 [3of_w0]")
    short_subber_name = contextual_folder / "[Judas] S01E04.mkv"
    assert MODULE.merge_member_matches_rule(short_subber_name, contextual_rule)
    wrong_season_short_name = Path("My Girlfriends Friend S02 [2of_w0]") / "[Judas] S02E04.mkv"
    assert not MODULE.merge_member_matches_rule(wrong_season_short_name, contextual_rule)

    wicked_source = Path("/media/kyz/sshglashtor/_w2003/Wicked Minds 2003 [w0]/Wicked Minds (2003)/Wicked.Minds.2003.mp4")
    wicked_rule = MODULE.rule_for(None, {"name": "Wicked Minds (2003)"}, wicked_source)
    assert wicked_rule is not None
    assert wicked_rule.kind == "western_movie_existing"
    assert wicked_rule.root == Path("/media/kyz/sshglashtor/_w2003/Wicked Minds 2003 [w0]")

    all_you_need_source = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "ALL.YOU.NEED.IS.KILL.2025.1080p.NF.WEB-DL.JPN.DDP5.1.H.264.MSubs-ToonsHub.mkv"
    )
    all_you_need_rule = MODULE.rule_for(
        None,
        {"name": all_you_need_source.name.removesuffix(".mkv")},
        all_you_need_source,
    )
    assert all_you_need_rule is not None
    assert all_you_need_rule.kind == "anime_movie"
    assert all_you_need_rule.display == "ALL YOU NEED IS KILL 2026"
    assert all_you_need_rule.root == Path("/media/kyz/sshflashtor/_as")
    assert "All You Need Is Kill" in all_you_need_rule.aliases

    with tempfile.TemporaryDirectory() as temp:
        existing_movie = Path(temp) / "ALL YOU NEED IS KILL 2026 [w0]"
        existing_movie.mkdir()
        existing_copy = existing_movie / (
            "ALL.YOU.NEED.IS.KILL.2026.1080p.AMZN.WEB-DL.DUAL.DDP5.1.H.264.MSubs-ToonsHub.mkv"
        )
        existing_copy.write_bytes(b"e" * 40)
        source_copy = Path(temp) / all_you_need_source.name
        source_copy.write_bytes(b"s" * 70)
        temp_rule = MODULE.replace(all_you_need_rule, root=Path(temp))
        destination, primary, prior_episodes, _prior, merge_sources = MODULE.destination_for(
            temp_rule, source_copy
        )
        assert destination == existing_movie
        assert primary == existing_movie
        assert prior_episodes is None
        assert merge_sources == []
        decision = MODULE.plan_anime_movie_duplicate(
            temp_rule, source_copy, [existing_movie], []
        )
        assert decision == ("existing", existing_copy, [])

    monkey_king_source = Path(
        "/media/kyz/sea8TB/Downloads/Monkey.King.The.Volcano.2019.720p.x264.Tv21.mkv"
    )
    monkey_king_rule = MODULE.rule_for(
        None,
        {"name": "Monkey.King.The.Volcano.2019.720p.x264.Tv21"},
        monkey_king_source,
    )
    assert monkey_king_rule is not None
    assert monkey_king_rule.kind == "eastern_movie_existing"
    assert monkey_king_rule.root == Path(
        "/media/kyz/sshglashtor/_em/Monkey King The Volcano, Qi Tian Da Sheng Zhi Huo Yan Shan 2019 [w0]"
    )
    romanized_monkey_rule = MODULE.rule_for(
        None,
        {"name": "Qi.Tian.Da.Sheng.Zhi.Huo.Yan.Shan.2019.720p"},
        Path("/media/kyz/Sea8TBG/Downloads/Qi.Tian.Da.Sheng.Zhi.Huo.Yan.Shan.2019.mkv"),
    )
    assert romanized_monkey_rule is not None
    assert romanized_monkey_rule.root == monkey_king_rule.root
    MODULE.validate_qbt_destination(
        "/api/v2/torrents/setLocation",
        {"hash": "monkey-king", "location": str(monkey_king_rule.root)},
    )
    for destination in (
        "/media/kyz/sshglashtor/_iu/Arisaka 2021 [w0]",
        "/media/kyz/sshhlashtor/_ws2sort/Leonardo S01 2021",
        "/media/kyz/sshglashtor/_wSequels/Spider-Man Trilogy [w0]",
        "/media/kyz/sshglashtor/_w2026/Example 2026 [w0]",
    ):
        MODULE.validate_qbt_destination(
            "/api/v2/torrents/setLocation",
            {"hash": "route-guard", "location": destination},
        )
    for destination, expected in (
        ("/media/kyz/sshflashtor/_iu/Arisaka 2021 [w0]", "Indonesian"),
        ("/media/kyz/sshflashtor/_ws2sort/Leonardo S01 2021", "Western series"),
        ("/media/kyz/sshhlashtor/_wSequels/Spider-Man Trilogy [w0]", "Western movie"),
        ("/media/kyz/sshhlashtor/_w2026/Example 2026 [w0]", "Western movie"),
    ):
        try:
            MODULE.validate_qbt_destination(
                "/api/v2/torrents/setLocation",
                {"hash": "route-guard", "location": destination},
            )
        except ValueError as exc:
            assert expected in str(exc), (destination, exc)
        else:
            raise AssertionError(f"unsafe library destination was accepted: {destination}")
    try:
        MODULE.validate_qbt_destination(
            "/api/v2/torrents/setLocation",
            {"hash": "monkey-king", "location": "/tmp/_em/unsafe"},
        )
    except ValueError as exc:
        assert "Eastern movie root" in str(exc)
    else:
        raise AssertionError("unsafe _em destination was accepted")

    class MonkeyKingQbt:
        @staticmethod
        def files(_torrent_hash: str) -> list[dict[str, object]]:
            return [{"name": "release/Monkey.King.The.Volcano.2019.mkv", "size": 1}]

    with tempfile.TemporaryDirectory() as temp:
        monkey_source = Path(temp) / "Monkey.King.The.Volcano.2019.mkv"
        monkey_source.write_bytes(b"x")
        movie_destination = MODULE.planned_destination(
            MonkeyKingQbt(),
            {"hash": "monkey-king"},
            monkey_king_rule,
            monkey_king_rule.root,
            monkey_king_rule.root / monkey_source.name,
            monkey_source,
        )
        assert movie_destination == monkey_king_rule.root / "release" / monkey_source.name

    class FakeQbt:
        @staticmethod
        def files(_torrent_hash: str) -> list[dict[str, object]]:
            return [{
                "name": "Wicked Minds (2003) [720p] [WEBRip] [YTS.MX]/Wicked.Minds.2003.720p.WEBRip.x264.AAC-[YTS.MX].mp4",
                "size": 1,
            }]

    with tempfile.TemporaryDirectory() as temp:
        wicked_source = Path(temp) / "Wicked.Minds.2003.720p.WEBRip.x264.AAC-[YTS.MX].mp4"
        wicked_source.write_bytes(b"x")
        wicked_info = {"hash": "wicked-hash"}
        wicked_destination = MODULE.planned_destination(
            FakeQbt(),
            wicked_info,
            wicked_rule,
            wicked_rule.root,
            wicked_rule.root,
            wicked_source,
        )
    assert wicked_destination == Path(
        "/media/kyz/sshglashtor/_w2003/Wicked Minds 2003 [w0]/"
        "Wicked Minds (2003) [720p] [WEBRip] [YTS.MX]/"
        "Wicked.Minds.2003.720p.WEBRip.x264.AAC-[YTS.MX].mp4"
    )

    with tempfile.TemporaryDirectory() as temp:
        old_save_path = Path(temp) / "old-save"
        release = old_save_path / "Wicked Minds (2003) [720p] [WEBRip] [YTS.MX]"
        subs = release / "Subs"
        subs.mkdir(parents=True)
        keep_srt = release / "Wicked.Minds.2003.srt"
        duplicate_srt = subs / "English [SDH].eng.srt"
        french_srt = subs / "French [Full].fre.srt"
        tracker_txt = release / "YIFYStatus.com.txt"
        promo_jpg = release / "www.YTS.MX.jpg"
        for path, data in (
            (keep_srt, b"english"),
            (duplicate_srt, b"english"),
            (french_srt, b"french"),
            (tracker_txt, b"x"),
            (promo_jpg, b"image"),
        ):
            path.write_bytes(data)

        class AuxiliaryQbt:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [
                    {"name": str(path.relative_to(old_save_path)), "size": path.stat().st_size}
                    for path in (keep_srt, duplicate_srt, french_srt, tracker_txt, promo_jpg)
                ]

        auxiliary_info = {"hash": "wicked-hash", "save_path": str(old_save_path)}
        cleanup = MODULE.qbt_auxiliary_cleanup(auxiliary_info, AuxiliaryQbt())
        assert set(cleanup) == {duplicate_srt, french_srt, tracker_txt, promo_jpg}
        snapshot = MODULE.cleanup_snapshot(cleanup)
        destination_root = Path(temp) / "new-save"
        old_save_path.rename(destination_root)
        rebased = MODULE.rebase_cleanup_snapshot(snapshot, old_save_path, destination_root)
        assert {Path(entry["path"]) for entry in MODULE.cleanup_entries(rebased)} == {
            destination_root / path.relative_to(old_save_path) for path in cleanup
        }

    judas_kusuriya = Path("/media/kyz/sshflashtor/_as-new/[Judas] Kusuriya - S03E06.mkv")
    judas_rule = MODULE.rule_for(None, {"name": judas_kusuriya.name}, judas_kusuriya)
    assert judas_rule is not None
    assert (judas_rule.season, judas_rule.episode) == (3, 6)
    assert "The Apothecary Diaries" in judas_rule.aliases
    with tempfile.TemporaryDirectory() as temp:
        kusuriya_season3 = Path(temp)
        old_absolute_release = kusuriya_season3 / "[SubsPlease] Kusuriya no Hitorigoto - 54 (480p).mkv"
        old_absolute_release.write_bytes(bytes(100))
        keepers = MODULE.preferred_files(kusuriya_season3, 3, 6)
        assert keepers == [old_absolute_release]

    younger_brothers = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "[SubsPlease] Uchi no Otouto-domo ga Sumimasen - 18 (480p) [683112CF].mkv"
    )
    younger_rule = MODULE.rule_for(None, {"name": younger_brothers.name}, younger_brothers)
    assert younger_rule is not None
    assert (younger_rule.season, younger_rule.episode, younger_rule.kind) == (1, 18, "anime_episode")
    assert "Please Excuse My Younger Brothers" in younger_rule.aliases
    assert younger_rule.year == 2026

    hotaru_source = Path(
        "/media/kyz/sshflashtor/_as-new/"
        "[ASW] Hotaru no Yomeiri - 05 [1080p HEVC][8369A8BA].mkv"
    )
    hotaru_rule = MODULE.rule_for(None, {"name": hotaru_source.name}, hotaru_source)
    assert hotaru_rule is not None
    assert (hotaru_rule.season, hotaru_rule.episode, hotaru_rule.kind) == (1, 5, "anime_episode")
    assert "Hotaru no Yomeiri" in hotaru_rule.aliases
    assert "Firefly Wedding" in hotaru_rule.aliases
    toaru_source = Path("/media/kyz/sshflashtor/_as-new/[Judas] Toaru Anbu - S01E05.mkv")
    toaru_rule = MODULE.rule_for(None, {"name": toaru_source.name}, toaru_source)
    assert toaru_rule is not None
    assert (toaru_rule.season, toaru_rule.episode, toaru_rule.kind) == (1, 5, "anime_episode")
    assert "A Certain Dark Side's ITEM" in toaru_rule.aliases
    assert MODULE.parse_episode("[ASW] Toaru Anbu no Item - 05.mkv", 1) == 5
    with tempfile.TemporaryDirectory() as temp:
        japanese_release = Path(temp) / "[SubsPlease] Hotaru no Yomeiri - 05 (480p).mkv"
        japanese_release.write_bytes(bytes(100))
        assert MODULE.preferred_files(Path(temp), 1, 5) == [japanese_release]

    lol_source = Path(
        "/media/kyz/Sea8TBG/Downloads/_ws2sort/"
        "LOL.Last.One.Laughing.Philippines.S02E05.720p.HEVC.x265-MeGusta.mkv"
    )
    lol_rule = MODULE.rule_for(None, {"name": "LOL Last One Laughing Philippines S02E05 720p"}, lol_source)
    assert lol_rule is not None
    assert (lol_rule.kind, lol_rule.season, lol_rule.episode) == ("live_action_episode", 2, 5)
    assert lol_rule.root == Path("/media/kyz/sshglashtor/_es2sort")
    assert lol_rule.year == 2026

    brothers_source = Path(
        "/media/kyz/sea8TB/Downloads/"
        "Brothers S01E04 4K ATVP WEB-DL DDP5 1 Atmos DV HDR H265-TT.mkv"
    )
    brothers_rule = MODULE.rule_for(
        None,
        {"name": "Brothers S01E04 4K ATVP WEB-DL DDP5 1 Atmos DV HDR H265-TT"},
        brothers_source,
    )
    assert brothers_rule is not None
    assert (brothers_rule.kind, brothers_rule.season, brothers_rule.episode) == ("live_action_episode", 1, 4)
    assert brothers_rule.root == Path("/media/kyz/sshhlashtor/_ws2sort")
    assert (brothers_rule.year, brothers_rule.total) == (2026, 8)
    with tempfile.TemporaryDirectory() as temp:
        folder_root = Path(temp)
        expected = folder_root / "Brothers S01 2026 [8Ew0]"
        expected.mkdir()
        (folder_root / "Brothers and Sisters S01 2026 [8Ew0]").mkdir()
        (folder_root / "Go Ahead, Brother S01 [6Ew0]").mkdir()
        (folder_root / "The Wolves of Real Estate The Alexander Brothers S01 2026 [3Ew0]").mkdir()
        assert MODULE.matching_brothers_2026_dirs(folder_root) == [expected]

    assert MODULE.format_episode_marker({5}) == "[5-5of_w0]"
    assert MODULE.format_episode_marker({7, 13}) == "[7-7,13of_w0]"
    assert MODULE.format_episode_marker({1, 2, 3, 4, 5, 6, 7, 13}) == "[-7,13of_w0]"
    assert MODULE.format_episode_marker(set(range(1, 19)), total=24) == "[18of24Ew0]"
    assert MODULE.format_episode_marker(set(range(1, 12)), total=12) == "[11of12Ew0]"
    assert MODULE.folder_marker_metadata("Uchi S01 [17of24Ew0]=check") == (24, "w0", "=check")
    assert MODULE.folder_marker_metadata("Title S02 [7-7of_w9]=raw") == (None, "w9", "=raw")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        mixed = root / "My Girlfriend's Friend S01 2026 [2of_w0]"
        target = root / "My Girlfriends Friend S01 2026 [5of_w0]"
        mixed.mkdir()
        correct = mixed / "My.Girlfriends.Friend.S01E02.REPACK.mkv"
        unrelated = mixed / "[Judas] Other Anime - S01E01.mkv"
        subtitle = mixed / "My.Girlfriends.Friend.S01E02.REPACK.en.srt"
        correct.write_bytes(b"episode")
        unrelated.write_bytes(b"different series")
        subtitle.write_text("subtitle", encoding="utf-8")
        rule = MODULE.Rule(
            "my_girlfriends_friend_s01", "anime_episode", root,
            "My Girlfriends Friend", ("My Girlfriends Friend",), 1, 5,
        )
        old_manual_alias_rows = MODULE.manual_alias_rows
        MODULE.manual_alias_rows = lambda: [{
            "alias": "My Girlfriends Friend",
            "canonical_title": "My Girlfriends Friend, Kanojo no Tomodachi, Kanotomo",
            "season": "1",
            "mapping_type": "alias_append",
            "active": "yes",
        }]
        try:
            rule = MODULE.expand_manual_rule_aliases(rule)
        finally:
            MODULE.manual_alias_rows = old_manual_alias_rows
        assert "Kanotomo" in rule.aliases
        assert "Kanojo no Tomodachi" in rule.display
        items, conflicts, count, _, losers = MODULE.build_merge_plan(
            [mixed], target, [], rule, root / "primary",
        )
        assert count == 2
        assert any(item.startswith(f"move=>{correct}=>") for item in items)
        assert any(item.startswith(f"move=>{subtitle}=>") for item in items)
        assert not conflicts
        assert not any(str(unrelated) in item for item in items)
        wrong_season = mixed / "My.Girlfriends.Friend.S02E03.mkv"
        wrong_season.write_bytes(b"wrong season")
        _, conflicts, _, _, _ = MODULE.build_merge_plan([mixed], target, [], rule, root / "primary")
        assert not conflicts
        assert wrong_season.is_file()
        numeric_dir = root / "My Girlfriends Friend S01 [2of_w0]"
        numeric_dir.mkdir()
        numbered = numeric_dir / "03.mkv"
        numbered.write_bytes(b"numbered episode")
        assert MODULE.merge_member_matches_rule(numbered, rule)
        assert MODULE.episode_key_for_rule(numbered, rule) == 3
        wrong_numeric_dir = root / "My Girlfriends Friend S02 [2of_w0]"
        wrong_numeric_dir.mkdir()
        wrong_numbered = wrong_numeric_dir / "03.mkv"
        wrong_numbered.write_bytes(b"wrong season")
        assert not MODULE.merge_member_matches_rule(wrong_numbered, rule)
        primary = root / "primary"
        primary.mkdir()
        duplicate = primary / "My.Girlfriends.Friend.S01E02.720p.mkv"
        duplicate.write_bytes(b"a second encode")
        items, conflicts, _, _, duplicate_losers = MODULE.build_merge_plan(
            [mixed], target, [], rule, primary,
        )
        assert not any(conflict.startswith("duplicate-episode-needs-selection:E02:") for conflict in conflicts)
        assert any(item.startswith(f"move=>{correct}=>") for item in items)
        assert not any(item.startswith(f"move=>{duplicate}=>") for item in items)
        assert duplicate_losers == [duplicate]
        # A sibling qB owner vetoes the entire merge before costly NAS reads.
        with patch.object(MODULE, "iter_videos", side_effect=AssertionError("scanned blocked merge")):
            assert MODULE.build_merge_plan([mixed], target, [correct], rule, primary) == (
                [], [f"qB-managed:{mixed}"], 0, 0, [],
            )
        _, _, _, _, qbt_managed_losers = MODULE.build_merge_plan(
            [mixed], target, [duplicate], rule, primary,
        )
        assert qbt_managed_losers == [], (
            "qB-managed duplicates must remain owned by their torrent and be reconciled by its row"
        )
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        existing_dir = root / "Aishiteru Game wo Owarasetai S01 [12Ew0]"
        existing_dir.mkdir()
        rule = MODULE.Rule(
            "i_want_to_end_this_love_game_s01", "anime_batch", root,
            "Aishiteru Game wo Owarasetai, I Want to End This Love Game",
            ("Aishiteru Game wo Owarasetai", "I Want to End This Love Game"),
            1, 12, total=12,
        )
        manifest = []
        existing_files = []
        for episode in range(1, 13):
            existing = existing_dir / f"[ASW] I Want to End This Love Game S01E{episode:02d}.mkv"
            existing.write_bytes(bytes(160 + episode))
            existing_files.append(existing)
            manifest.append({
                "name": f"[Trix] I Want to End this Love Game S01E{episode:02d}.mkv",
                "size": 100 + episode,
            })
        assert MODULE.plan_qbt_batch_source_wins(
            manifest, rule, [existing_dir], [],
        ) == existing_files
    with tempfile.TemporaryDirectory() as temp:
        subsplease = Path(temp) / "[SubsPlease] episode.mkv"
        subsplease.write_bytes(bytes(100))
        assert MODULE.choose_preferred("Trix", 90, [subsplease]) == ("source", subsplease)
        assert MODULE.choose_preferred("Judas", 89, [subsplease]) == ("source", subsplease)
        assert MODULE.choose_preferred("Judas", 90, [subsplease]) == ("existing", subsplease)
        trix = Path(temp) / "[Trix] Firefly Wedding S01E05.mkv"
        trix.write_bytes(bytes(218))
        old_subsplease = Path(temp) / "[SubsPlease] Hotaru no Yomeiri - 05 (480p).mkv"
        old_subsplease.write_bytes(bytes(372))
        winner, keeper, losers = MODULE.choose_episode_keeper("ASW", 250, [trix, old_subsplease])
        assert (winner, keeper, losers) == ("existing", trix, [old_subsplease])

        megusta_720 = Path(temp) / "LOL.S02E05.720p.x265-MeGusta.mkv"
        megusta_720.write_bytes(bytes(436))
        winner, keeper, losers = MODULE.choose_episode_keeper("MeGusta", 623, [megusta_720])
        assert (winner, keeper, losers) == ("existing", megusta_720, [])
        winner, keeper, losers = MODULE.choose_episode_keeper("MeGusta", 400, [megusta_720])
        assert (winner, keeper, losers) == ("source", None, [megusta_720])
        winner, keeper, _ = MODULE.choose_episode_keeper("Judas", 150, [trix])
        assert (winner, keeper) == ("source", None)
        winner, keeper, _ = MODULE.choose_episode_keeper("Judas", 200, [trix])
        assert (winner, keeper) == ("existing", trix)

        english_candidate = Path(temp) / "[Erai-raws] Marronnier E08 MultiSub.mkv"
        no_english_keeper = Path(temp) / "Marronnier E08 720p x265-MeGusta.mkv"
        english_candidate.write_bytes(bytes(182))
        no_english_keeper.write_bytes(bytes(175))
        original_inspect_receipt = MODULE.inspect_cached_receipt

        def subtitle_receipt(path: Path) -> dict[str, object]:
            return {
                "english_subtitle_streams": ([{"language": "eng"}]
                    if path == english_candidate else []),
            }

        MODULE.inspect_cached_receipt = subtitle_receipt
        try:
            assert MODULE.choose_episode_keeper(
                "Other", english_candidate.stat().st_size, [no_english_keeper],
                english_candidate.name, source_path=english_candidate,
            ) == ("source", None, [no_english_keeper])
            assert MODULE.choose_episode_keeper(
                "Other", no_english_keeper.stat().st_size, [english_candidate],
                no_english_keeper.name, source_path=no_english_keeper,
            ) == ("existing", english_candidate, [])
        finally:
            MODULE.inspect_cached_receipt = original_inspect_receipt

        unlabeled_judas = Path(temp) / "[Judas] Kanotomo - S01E01.mkv"
        unlabeled_judas.write_bytes(bytes(71))
        assert MODULE.choose_episode_keeper(
            "ToonHub", 282, [unlabeled_judas], "My.Girlfriends.Friend.S01E01.UNCENSORED.REPACK.mkv",
        ) == ("source", None, [])

        version_1 = Path(temp) / "[SubsPlease] Example - 01 (480p).mkv"
        version_2 = Path(temp) / "[SubsPlease] Example - 01v2 (480p).mkv"
        version_1.write_bytes(bytes(100))
        version_2.write_bytes(bytes(110))
        assert MODULE.release_version(version_1.name) == 1
        assert MODULE.release_version(version_2.name) == 2
        assert MODULE.choose_episode_keeper("Trix", 200, [version_1, version_2]) == (
            "existing", version_2, [version_1],
        )
        assert MODULE.choose_episode_keeper(
            "SubsPlease", 110, [version_1], version_2.name
        ) == ("source", None, [version_1])
        assert MODULE.choose_episode_keeper(
            "SubsPlease", 111, [version_1], version_2.name
        ) == ("existing", version_1, [])

        repack = Path(temp) / "My.Girlfriends.Friend.S01E01.REPACK.UNCENSORED.mkv"
        assert MODULE.release_version(repack.name) > MODULE.release_version(version_1.name)
        assert MODULE.version_candidate([
            (version_1.name, 280_000_000, version_1, False),
            (repack.name, 281_500_000, repack, False),
        ])[2] == repack
        assert MODULE.version_candidate([
            (version_1.name, 280_000_000, version_1, False),
            (repack.name, 311_000_000, repack, False),
        ])[2] == version_1

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        existing = root / "Petals of Reincarnation S01 [2Ew0]"
        duplicate = root / "Petals of Reincarnation S01 [2Ew0]=dup"
        existing.mkdir()
        duplicate.mkdir()
        sp1 = existing / "[SubsPlease] Reincarnation no Kaben - 01 (480p).mkv"
        sp2 = existing / "[SubsPlease] Reincarnation no Kaben - 02v2 (480p).mkv"
        judas1 = duplicate / "[Judas] Reincarnation - S01E01.mkv"
        for path, size in ((sp1, 100), (sp2, 110), (judas1, 400)):
            path.write_bytes(bytes(size))
        incoming = []
        for episode in (1, 2):
            source = root / f"[Trix] Petals of Reincarnation S01E{episode:02d}.mkv"
            source.write_bytes(bytes(300))
            incoming.append({"name": source.name, "source": str(source), "size": 300})
        batch_rule = MODULE.Rule(
            "petals_s01", "anime_batch", root, "Petals of Reincarnation",
            ("Reincarnation no Kaben", "Petals of Reincarnation"), 1, total=13,
        )
        assert MODULE.merge_member_matches_rule(sp1, batch_rule)
        assert MODULE.episode_key_for_rule(sp1, batch_rule) == 1
        assert MODULE.merge_member_matches_rule(sp2, batch_rule)
        assert MODULE.episode_key_for_rule(sp2, batch_rule) == 2
        assert MODULE.choose_episode_keeper("Trix", 300, [sp1, judas1]) == (
            "existing", sp1, [judas1],
        )
        decision = MODULE.plan_qbt_batch_duplicate_keepers(
            incoming, batch_rule, [existing, duplicate], [],
        )
        assert decision is not None
        keepers, losers = decision
        assert keepers == [
            {"episode": 1, "path": str(sp1), "size": 100, "group": "SubsPlease"},
            {"episode": 2, "path": str(sp2), "size": 110, "group": "SubsPlease"},
        ]
        assert losers == [str(judas1)]
        incoming[0]["size"] = 90
        assert MODULE.plan_qbt_batch_duplicate_keepers(
            incoming, batch_rule, [existing, duplicate], [],
        ) is None

        toaru_asw = root / "[ASW] Toaru Anbu no Item - 05.mkv"
        toaru_asw.write_bytes(bytes(316))
        toaru_subsplease = root / "[SubsPlease] Toaru Anbu no Item - 05.mkv"
        toaru_subsplease.write_bytes(bytes(381))
        winner, keeper, losers = MODULE.choose_episode_keeper("Judas", 151, [toaru_asw, toaru_subsplease])
        assert (winner, keeper, losers) == ("source", None, [toaru_asw, toaru_subsplease])

        snapshot = MODULE.cleanup_snapshot([sp1])
        assert MODULE.cleanup_entries(snapshot)[0]["size"] == sp1.stat().st_size
        old_root = root / "old-season"
        new_root = root / "canonical-season"
        old_root.mkdir()
        old_duplicate = old_root / "duplicate.mkv"
        old_duplicate.write_bytes(b"same frozen bytes")
        frozen = MODULE.cleanup_snapshot([old_duplicate])
        old_root.rename(new_root)
        rebased = MODULE.rebase_cleanup_snapshot(frozen, old_root, new_root, require_under_old=True)
        rebased_entry = MODULE.cleanup_entries(rebased)[0]
        assert Path(rebased_entry["path"]) == new_root / "duplicate.mkv"
        assert rebased_entry["sha256"] == MODULE.sha256_file(new_root / "duplicate.mkv")

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final_root = base / "_as"
        staging_root = base / "_as-new"
        final_root.mkdir()
        staging_root.mkdir()
        existing_dir = final_root / "Aishiteru Game wo Owarasetai, I Want to End this Love Game S01 [12Ew0]"
        existing_dir.mkdir()
        existing_e01 = existing_dir / "[ASW] Aishiteru Game wo Owarasetai - 01 [1080p HEVC].mkv"
        existing_e01.write_bytes(bytes(120))
        existing_e03 = existing_dir / "[ASW] Aishiteru Game wo Owarasetai - 03 [1080p HEVC].mkv"
        existing_e03.write_bytes(bytes(90))
        staging_existing_dir = staging_root / "Aishiteru Game wo Owarasetai S01 [12Ew0]"
        staging_existing_dir.mkdir()
        existing_e02 = staging_existing_dir / "[ASW] Aishiteru Game wo Owarasetai - 02 [1080p HEVC].mkv"
        existing_e02.write_bytes(bytes(100))
        # qB's content_path is the whole staging root; it must not make
        # detached episode folders inside that root appear qB-managed.
        qbt_content = staging_root
        qbt_files = []
        for episode, size in ((1, 100), (2, 150)):
            name = (
                existing_e02.name if episode == 2
                else f"[Trix] I Want to End this Love Game S01E{episode:02d}.mkv"
            )
            (qbt_content / name).write_bytes(bytes([episode]) * size)
            qbt_files.append({"name": name, "size": size, "priority": 1})
        batch_rule = MODULE.Rule(
            "i_want_to_end_this_love_game_s01", "anime_batch", final_root,
            "Aishiteru Game wo Owarasetai, I Want to End This Love Game",
            ("Aishiteru Game wo Owarasetai", "I Want to End This Love Game"),
            1, 12, year=2026, total=12,
        )
        original_roots = (MODULE.ANIME_FINAL, MODULE.ANIME_STAGING)
        original_rule_for = MODULE.rule_for
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final_root, staging_root
        MODULE.rule_for = lambda _client, _info, _source: batch_rule

        class MixedKeeperQbt:
            def __init__(self) -> None:
                self.content = qbt_content
                self.removed = False

            @staticmethod
            def _info_row(content: Path) -> dict[str, object]:
                return {
                    "hash": "mixed-batch",
                    "name": "[Trix] I Want to End this Love Game S01 Batch",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(content.parent),
                    "content_path": str(content),
                }

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed:
                    return []
                row = self._info_row(self.content)
                return [row] if torrent_hash in (None, "mixed-batch") else []

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return qbt_files

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                location.mkdir(parents=True, exist_ok=True)
                for entry in qbt_files:
                    source = self.content / str(entry["name"])
                    destination = location / str(entry["name"])
                    source.rename(destination)
                if not any(self.content.iterdir()):
                    self.content.rmdir()
                self.content = location

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert not delete_files
                self.removed = True

        try:
            qbt = MixedKeeperQbt()
            planned = MODULE.build_plan(qbt)
            assert len(planned) == 1
            assert planned[0]["status"] == "apply", planned[0]["reason"]
            assert planned[0]["action"] == "merge_qbt_batch"
            keepers = json.loads(planned[0]["batch_keeper_plan"])
            assert [(item["episode"], item["origin"]) for item in keepers] == [
                (1, "qbt"), (2, "existing"),
            ]
            assert MODULE.cleanup_entries(planned[0]["cleanup_extras"])[0]["path"] == str(existing_e01)
            assert json.loads(planned[0]["batch_cleanup_dirs"]) == [str(staging_existing_dir)]
            original_integrity_check = MODULE.verify_media_integrity
            MODULE.verify_media_integrity = MODULE.sha256_file
            try:
                applied = MODULE.apply_rows(qbt, planned)
                assert applied[0]["result"] == "merged_qbt_batch_and_qbt_removed", applied[0]["detail"]
                assert qbt.removed
                assert len(json.loads(applied[0]["member_receipts"])) == 2
                assert (planned[0]["destination_dir"] and Path(planned[0]["destination_dir"]).is_dir())
                assert not existing_e01.exists()
                assert not existing_e02.exists()
                assert (Path(planned[0]["destination_dir"]) / existing_e02.name).read_bytes() == bytes(100)
                assert existing_e03.is_file()
                assert not staging_existing_dir.exists()
                assert MODULE.verify_rows(qbt, planned, applied) == 0
            finally:
                MODULE.verify_media_integrity = original_integrity_check
        finally:
            MODULE.rule_for = original_rule_for
            MODULE.destination_for = original_destination_for
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = original_roots

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        save_path = root / "_as-new"
        destination_dir = root / "_as" / "Overlap S01 [2Ew0]"
        save_path.mkdir()
        destination_dir.mkdir(parents=True)
        existing_name = "[SubsPlease] Overlap S01 - 02 (480p).mkv"
        existing = destination_dir / existing_name
        existing.write_bytes(b"existing episode two")
        qbt_names = [
            "[Trix] Overlap S01E01.mkv",
            existing_name,
        ]
        qbt_sources = [save_path / name for name in qbt_names]
        qbt_sources[0].write_bytes(b"qB episode one")
        qbt_sources[1].write_bytes(b"larger qB episode two loser")
        qbt_entries = [
            {"name": path.name, "size": path.stat().st_size, "priority": 1}
            for path in qbt_sources
        ]
        rule = MODULE.Rule(
            "overlap_s01", "anime_batch", destination_dir.parent,
            "Overlap", ("Overlap",), 1, 2, year=2026, total=2,
        )
        old_rule_for = MODULE.rule_for
        old_integrity = MODULE.verify_media_integrity
        MODULE.rule_for = lambda _client, _info, _source: rule
        MODULE.verify_media_integrity = MODULE.sha256_file

        class SameNameMixedBatchQbt:
            def __init__(self) -> None:
                self.save_path = save_path
                self.removed = False

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "overlap-batch"):
                    return []
                return [{
                    "hash": "overlap-batch",
                    "name": "Overlap S01 batch",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(self.save_path),
                    "content_path": str(self.save_path),
                }]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return qbt_entries

            def rename_file(self, _torrent_hash: str, old_path: str, new_path: str) -> None:
                source = self.save_path / old_path
                destination = self.save_path / new_path
                source.rename(destination)
                for entry in qbt_entries:
                    if entry["name"] == old_path:
                        entry["name"] = new_path

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                location.mkdir(parents=True, exist_ok=True)
                for entry in qbt_entries:
                    (self.save_path / str(entry["name"])).rename(location / str(entry["name"]))
                self.save_path = location

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        try:
            qbt = SameNameMixedBatchQbt()
            planned = [
                {
                    "name": name,
                    "source": str(path),
                    "destination": str(destination_dir / name),
                    "size": path.stat().st_size,
                }
                for name, path in zip(qbt_names, qbt_sources)
            ]
            planned.sort(key=lambda item: str(item["name"]).casefold())
            keepers = [
                {
                    "episode": 1,
                    "origin": "qbt",
                    "name": qbt_names[0],
                    "path": str(destination_dir / qbt_names[0]),
                    "destination": str(destination_dir / qbt_names[0]),
                    "size": qbt_sources[0].stat().st_size,
                    "group": "Trix",
                },
                {
                    "episode": 2,
                    "origin": "existing",
                    "name": existing_name,
                    "path": str(existing),
                    "destination": str(existing),
                    "size": existing.stat().st_size,
                    "group": "SubsPlease",
                    "sha256": MODULE.sha256_file(existing),
                },
            ]
            row = {
                "hash": "overlap-batch",
                "qbt_name": "Overlap S01 batch",
                "source": str(qbt_sources[0]),
                "destination_dir": str(destination_dir),
                "batch_members": json.dumps(planned),
                "batch_keeper_plan": json.dumps(keepers),
                "cleanup_extras": "[]",
                "batch_cleanup_dirs": "[]",
                "merge_sources": "",
            }
            receipts = MODULE.apply_qbt_batch_mixed(qbt, row, qbt.info()[0])
            assert qbt.removed
            assert len(receipts) == 2
            assert existing.read_bytes() == b"existing episode two"
            assert (destination_dir / qbt_names[0]).read_bytes() == b"qB episode one"
            assert not list(destination_dir.glob("*.qbt-duplicate-*.mkv"))
            result = {
                "hash": "overlap-batch",
                "result": "merged_qbt_batch_and_qbt_removed",
                "member_receipts": json.dumps(receipts),
            }
            assert MODULE.verify_rows(qbt, [row], [result]) == 0
        finally:
            MODULE.rule_for = old_rule_for
            MODULE.verify_media_integrity = old_integrity

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        incoming = root / "incoming"
        destination_dir = root / "_w2026"
        incoming.mkdir()
        destination_dir.mkdir()
        source = incoming / "Exact Movie 2026.mkv"
        keeper = destination_dir / source.name
        source.write_bytes(b"same movie payload")
        keeper.write_bytes(b"same movie payload")
        info_row = {
            "hash": "exact-movie-duplicate",
            "name": source.stem,
            "progress": 1,
            "amount_left": 0,
            "save_path": str(incoming),
            "content_path": str(source),
        }

        class ExactMovieDuplicateQbt:
            @staticmethod
            def info() -> list[dict[str, object]]:
                return [info_row]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": source.name, "size": source.stat().st_size, "priority": 1}]

        old_rule_for = MODULE.rule_for
        old_load_library_index = MODULE.load_library_index
        MODULE.rule_for = lambda _client, _info, _source: MODULE.Rule(
            "exact_movie", "western_movie_existing", destination_dir,
            "Exact Movie 2026", ("Exact Movie",), None, None, year=2026,
        )
        MODULE.load_library_index = lambda *_args: 0
        try:
            planned = MODULE.build_plan(ExactMovieDuplicateQbt())
            assert len(planned) == 1 and planned[0]["action"] == "delete_qbt_duplicate", planned
            assert planned[0]["cleanup_path"] == str(keeper), planned[0]
            assert int(planned[0]["cleanup_size"]) == keeper.stat().st_size, planned[0]
        finally:
            MODULE.rule_for = old_rule_for
            MODULE.load_library_index = old_load_library_index

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final_root = base / "_as"
        staging_root = base / "_as-new"
        final_root.mkdir()
        staging_root.mkdir()
        keeper_dir = final_root / "Reincarnation no Kaben, Petals of Reincarnation S01 [2Ew0]"
        duplicate_dir = final_root / "Reincarnation no Kaben, Petals of Reincarnation S01 [2Ew0]=dup"
        partial_dir = staging_root / "Reincarnation no Kaben, Petals of Reincarnation S01 [1-1of_w0]"
        keeper_dir.mkdir()
        duplicate_dir.mkdir()
        partial_dir.mkdir()
        keeper_files = []
        for episode in (1, 2):
            path = keeper_dir / f"[SubsPlease] Petals of Reincarnation - {episode:02d} (480p).mkv"
            path.write_bytes(bytes([episode]) * 100)
            keeper_files.append(path)
        redundant = duplicate_dir / "[Judas] Petals of Reincarnation - S01E01.mkv"
        redundant.write_bytes(bytes(300))
        partial_duplicate = partial_dir / "[SubsPlease] Petals of Reincarnation - 01 (480p).mkv"
        partial_duplicate.write_bytes(bytes(250))

        qbt_content = staging_root / "[Trix] Petals of Reincarnation S01 Batch"
        qbt_content.mkdir()
        qbt_files = []
        for episode in (1, 2):
            name = f"[Trix] Petals of Reincarnation S01E{episode:02d}.mkv"
            path = qbt_content / name
            path.write_bytes(bytes([episode + 2]) * 400)
            qbt_files.append({"name": name, "size": path.stat().st_size, "priority": 1})

        original_roots = (MODULE.ANIME_FINAL, MODULE.ANIME_STAGING)
        original_rule_for = MODULE.rule_for
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final_root, staging_root
        batch_rule = MODULE.Rule(
            "petals_s01", "anime_batch", final_root,
            "Petals of Reincarnation", ("Petals of Reincarnation", "Reincarnation no Kaben"),
            1, 2, year=2026, total=2,
        )
        MODULE.rule_for = lambda _client, _info, _source: batch_rule

        class PetalsBatchQbt:
            def __init__(self) -> None:
                self.info_row: dict[str, object] | None = {
                    "hash": "petals-batch",
                    "name": "[Trix] Petals of Reincarnation S01 Batch",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(staging_root),
                    "content_path": str(qbt_content),
                }

            def info(self) -> list[dict[str, object]]:
                return [self.info_row] if self.info_row else []

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return qbt_files

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is True
                for path in qbt_content.iterdir():
                    path.unlink()
                self.info_row = None

        old_verify = MODULE.verify_media_integrity
        MODULE.verify_media_integrity = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
        old_manual_alias_rows = MODULE.manual_alias_rows
        MODULE.manual_alias_rows = lambda: [
            {
                "alias": alias,
                "canonical_title": "Reincarnation no Kaben, Petals of Reincarnation",
                "season": "1",
                "mapping_type": "alias_append",
                "active": "yes",
            }
            for alias in ("Reincarnation", "Reincarnation no Kaben", "Petals of Reincarnation")
        ]
        try:
            client = PetalsBatchQbt()
            expanded_rule = MODULE.expand_manual_rule_aliases(batch_rule)
            discovered = MODULE.destination_for(expanded_rule, qbt_content / qbt_files[0]["name"])
            assert discovered[0] == keeper_dir and discovered[2] is None, discovered
            direct_manifest = MODULE.qbt_batch_manifest(client, client.info()[0], discovered[0])
            direct_decision = MODULE.plan_qbt_batch_duplicate_keepers(
                direct_manifest,
                expanded_rule,
                [path for path in (discovered[0], discovered[2], *discovered[4]) if path],
                MODULE.current_qbt_paths(client),
            )
            assert direct_decision is not None, (direct_manifest, expanded_rule, discovered)
            planned_rows = MODULE.build_plan(client)
            assert len(planned_rows) == 1
            planned_row = planned_rows[0]
            assert planned_row["status"] == "apply", planned_row["reason"]
            assert planned_row["action"] == "delete_qbt_duplicate"
            assert len(json.loads(planned_row["batch_keeper_plan"])) == 2
            assert set(json.loads(planned_row["batch_cleanup_dirs"])) == {
                str(duplicate_dir), str(partial_dir),
            }

            def unexpected_decode(_path: Path) -> str:
                raise AssertionError("duplicate-only batch cleanup must not full-decode keepers")

            MODULE.verify_media_integrity = unexpected_decode
            applied = MODULE.apply_rows(client, [planned_row])
            assert applied[0]["result"] == "deleted_qbt_batch_duplicate", applied[0]
            member_receipts = json.loads(applied[0]["member_receipts"])
            assert all("file_identity" in receipt and not receipt.get("sha256") for receipt in member_receipts)
            assert MODULE.verify_rows(client, [planned_row], applied) == 0
            final_keeper_dir = Path(planned_row["destination_dir"])
            assert final_keeper_dir.is_dir()
            assert keeper_dir == final_keeper_dir and keeper_dir.is_dir()
            assert not duplicate_dir.exists()
            assert not partial_dir.exists()
            assert not qbt_content.exists()
            assert [path.stat().st_size for path in sorted(final_keeper_dir.iterdir())] == [100, 100]
        finally:
            MODULE.verify_media_integrity = old_verify
            MODULE.manual_alias_rows = old_manual_alias_rows
            MODULE.rule_for = original_rule_for
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = original_roots

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        removed_source = root / "large-1080p.mkv"
        old_keeper_path = root / "small-720p.mkv"
        sibling_dir = root / "season-22"
        sibling_dir.mkdir()
        sibling_episode = sibling_dir / "episode-22.mkv"
        sibling_episode.write_bytes(b"different verified episode")
        moved_keeper_path = root / "Let's Make a Deal S18 2026 [60-60of_w0]" / old_keeper_path.name
        moved_keeper_path.parent.mkdir()
        moved_keeper_path.write_bytes(b"verified smaller keeper")

        class AbsentQbt:
            @staticmethod
            def info(_torrent_hash: str | None = None) -> list[dict[str, object]]:
                return []

        delete_row = {
            "hash": "large-hash",
            "status": "apply",
            "action": "delete_qbt_duplicate",
            "qbt_name": "Let's Make a Deal 1080p duplicate",
            "source": str(removed_source),
            "cleanup_path": str(old_keeper_path),
            "merge_sources": str(sibling_dir),
            "cleanup_extras": "[]",
        }
        keeper_result = {
            "hash": "small-hash",
            "result": "moved_and_qbt_removed",
            "source": str(old_keeper_path),
            "destination": str(moved_keeper_path),
        }
        old_verify = MODULE.verify_media_integrity
        MODULE.verify_media_integrity = lambda path, **_kwargs: "playable" if Path(path).is_file() else None
        try:
            assert MODULE.verify_rows(AbsentQbt(), [delete_row], [keeper_result]) == 0, {
                "source_exists": removed_source.exists(),
                "keeper_exists": moved_keeper_path.is_file(),
                "unmerged_sibling_exists": sibling_dir.exists(),
                "moved_paths_key": str(old_keeper_path),
                "keeper_source": keeper_result["source"],
                "keeper_result": keeper_result["result"],
            }
            assert sibling_episode.read_bytes() == b"different verified episode"
        finally:
            MODULE.verify_media_integrity = old_verify

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        removed_source = root / "ASW-Doumo-E12.mkv"
        removed_keeper_source = root / "Judas-Doumo-E12.mkv"
        moved_keeper_source = root / "SubsPlease-Doumo-E12.mkv"
        final_keeper = root / "_as" / "Doumo S01 [12Ew0]" / moved_keeper_source.name
        final_keeper.parent.mkdir(parents=True)
        final_keeper.write_bytes(b"verified smaller SubsPlease keeper")

        class AbsentQbt:
            @staticmethod
            def info(_torrent_hash: str | None = None) -> list[dict[str, object]]:
                return []

        rows = [
            {
                "hash": "asw-doumo-hash",
                "status": "apply",
                "action": "delete_qbt_duplicate",
                "qbt_name": "ASW Doumo E12",
                "source": str(removed_source),
                "cleanup_path": str(removed_keeper_source),
                "cleanup_extras": "[]",
            },
            {
                "hash": "judas-doumo-hash",
                "status": "apply",
                "action": "delete_qbt_duplicate",
                "qbt_name": "Judas Doumo E12",
                "source": str(removed_keeper_source),
                "cleanup_path": str(moved_keeper_source),
                "merge_plan": f"move=>{moved_keeper_source}=>{final_keeper}",
                "merge_sources": "",
                "cleanup_extras": "[]",
            },
        ]
        results = [
            {"hash": "asw-doumo-hash", "result": "deleted_qbt_and_file"},
            {"hash": "judas-doumo-hash", "result": "deleted_qbt_duplicate_and_merged"},
        ]
        old_verify = MODULE.verify_media_integrity
        MODULE.verify_media_integrity = lambda path, **_kwargs: "playable" if Path(path).is_file() else None
        try:
            failures = MODULE.verify_rows(AbsentQbt(), rows, results)
            assert failures == 0, {
                "failures": failures,
                "final_keeper_exists": final_keeper.is_file(),
                "removed_sources_exist": [removed_source.exists(), removed_keeper_source.exists(), moved_keeper_source.exists()],
            }
        finally:
            MODULE.verify_media_integrity = old_verify

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        final_root = root / "_as"
        staging_root = root / "_as-new"
        qbt_root = root / "download"
        final_root.mkdir()
        qbt_root.mkdir()
        season = staging_root / "Black Clover S02 2026 [12of13Ew0]=check"
        season.mkdir(parents=True)
        for episode in range(171, 183):
            (season / f"[SubsPlease] Black Clover - {episode} (480p).mkv").write_bytes(
                bytes([episode % 256]) * (100 + episode)
            )
        source = qbt_root / "Black.Clover.S02E12.ToonsHub.mkv"
        source.write_bytes(b"larger duplicate" * 100)
        manifest = [{"name": source.name, "size": source.stat().st_size, "priority": 1}]
        info = {
            "hash": "black-clover-duplicate",
            "name": "Black.Clover.S02E12.ToonsHub",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(qbt_root),
            "content_path": str(qbt_root),
        }

        class BlackCloverDuplicateQbt:
            def __init__(self) -> None:
                self.removed = False

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "black-clover-duplicate"):
                    return []
                return [info]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return manifest

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is True
                source.unlink()
                self.removed = True

        original_roots = (MODULE.ANIME_FINAL, MODULE.ANIME_STAGING)
        original_rule_for = MODULE.rule_for
        original_verify = MODULE.verify_media_integrity
        original_sleep = MODULE.time.sleep
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final_root, staging_root
        clover_rule = MODULE.Rule(
            "black_clover_s02", "anime_episode", staging_root, "Black Clover",
            ("Black Clover",), 2, 12, year=2026, total=13,
        )
        MODULE.rule_for = lambda _client, _info, _source: clover_rule
        MODULE.verify_media_integrity = lambda path, **_kwargs: MODULE.sha256_file(path)
        MODULE.time.sleep = lambda _seconds: None
        try:
            client = BlackCloverDuplicateQbt()
            planned = MODULE.build_plan(client)
            assert len(planned) == 1
            row = planned[0]
            assert row["action"] == "delete_qbt_duplicate" and row["status"] == "apply", row
            assert Path(row["destination_dir"]).parent == staging_root
            assert row["merge_count"] == "0"
            applied = MODULE.apply_rows(client, planned)
            assert applied[0]["result"] == "deleted_qbt_and_file", applied[0]
            destination = Path(row["destination_dir"])
            assert season == destination and season.exists() and not source.exists() and client.removed
            assert len(list(destination.glob("*.mkv"))) == 12
            assert MODULE.verify_rows(client, planned, applied) == 0
        finally:
            MODULE.time.sleep = original_sleep
            MODULE.verify_media_integrity = original_verify
            MODULE.rule_for = original_rule_for
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = original_roots

    rows = [
        {"hash": "a1", "status": "apply"},
        {"hash": "b2", "status": "apply"},
        {"hash": "c3", "status": "review"},
    ]
    old = os.environ.get("QBT_SORT_HASHES")
    try:
        os.environ["QBT_SORT_HASHES"] = "B2"
        assert MODULE.select_rows_for_hashes(rows, required=True) == [rows[1]]
        os.environ["QBT_SORT_HASHES"] = "c3"
        try:
            MODULE.select_rows_for_hashes(rows, required=True)
        except ValueError:
            pass
        else:
            raise AssertionError("review-only hash was accepted for apply")
        os.environ.pop("QBT_SORT_HASHES")
        try:
            MODULE.select_rows_for_hashes(rows, required=True)
        except ValueError:
            pass
        else:
            raise AssertionError("selected mode accepted an empty selection")
    finally:
        if old is None:
            os.environ.pop("QBT_SORT_HASHES", None)
        else:
            os.environ["QBT_SORT_HASHES"] = old

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        folder = root / "Season"
        folder.mkdir()
        video = folder / "episode.mkv"
        video.write_bytes(b"episode")
        assert MODULE.qbt_owns_path({"content_path": str(folder)}, video)
        assert MODULE.qbt_owns_path({"content_path": str(video)}, folder)
        assert not MODULE.qbt_owns_path({"content_path": str(video)}, root / "Other")
        assert not MODULE.qbt_owns_path({"content_path": "relative/path"}, root)

        class ExactMembers:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": "[SubsPlease] VERTEX FORCE - 01 (480p).mkv", "priority": 1}]

        class UnavailableMembers:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                raise MODULE.QbtError("fixture qB file list unavailable")

        class DisabledMember:
            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": "disabled.mkv", "priority": 0}]

        batch = {"hash": "vertex", "content_path": str(root)}
        vertex_file = root / "[SubsPlease] VERTEX FORCE - 01 (480p).mkv"
        unrelated_folder = root / "Romelia Senki S01"
        assert MODULE.qbt_owns_path(batch, vertex_file, ExactMembers())
        assert MODULE.qbt_owns_path(batch, root, ExactMembers())
        assert not MODULE.qbt_owns_path(batch, unrelated_folder, ExactMembers())
        assert MODULE.qbt_owns_path(batch, unrelated_folder, UnavailableMembers())
        assert MODULE.qbt_owns_path(batch, root / "disabled.mkv", DisabledMember())

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        eastern_staging = base / "_es2sort"
        eastern_final = base / "_es"
        eastern_staging.mkdir()
        eastern_final.mkdir()
        old_dir = eastern_staging / "Final Table S01 2026 KOREAN [-2,4,6-12of12Ew0]=check=raw"
        alias_dir = eastern_staging / "Final Table S01 2026 KOREAN [-2,4,6-10of12Ew0]=check=raw"
        old_dir.mkdir()
        alias_dir.mkdir()
        for episode in (1, 2, 4, 6, 7, 8, 9, 10, 11, 12):
            (old_dir / f"Final.Table.S01E{episode:02d}.mkv").write_bytes(bytes([episode]) * 100)
        (alias_dir / "Final.Table.S01E06.mkv").write_bytes(b"smaller ep6")
        source = old_dir / "Final.Table.S01E05.1080p.mkv"
        source.write_bytes(b"qbt episode five")
        extras_dir = old_dir / "Screens"
        extras_dir.mkdir()
        extras = [
            old_dir / "Final.Table.S01E05.1080p.nfo",
            old_dir / "Torrent Downloaded From UIndex.txt",
            extras_dir / "screen0001.jpg",
        ]
        for extra in extras:
            extra.write_bytes(extra.name.encode())
        entry = {"name": source.name, "size": source.stat().st_size, "priority": 1}
        original_roots = (MODULE.EASTERN_STAGING, MODULE.EASTERN_FINAL)
        original_rule_for = MODULE.rule_for
        original_integrity = MODULE.verify_media_integrity
        MODULE.EASTERN_STAGING, MODULE.EASTERN_FINAL = eastern_staging, eastern_final
        final_table_rule = MODULE.Rule(
            "final_table", "live_action_episode", eastern_staging,
            "Final Table", ("Final Table",), 1, 5, year=2026, total=12,
        )
        MODULE.rule_for = lambda _client, _info, _source: final_table_rule

        class ExistingPrimaryQbt:
            def __init__(self) -> None:
                self.current_path = source
                self.removed = False
                self.move_calls: list[tuple[Path, Path]] = []

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "final-table"):
                    return []
                return [{
                    "hash": "final-table",
                    "name": "Final Table S01E05 1080p",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(self.current_path.parent),
                    "content_path": str(self.current_path),
                }]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [entry]

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                assert self.current_path.is_file(), "qB source was moved outside qB"
                location.mkdir(parents=True, exist_ok=True)
                target = location / self.current_path.name
                self.move_calls.append((self.current_path, target))
                self.current_path.rename(target)
                self.current_path = target

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert not delete_files
                self.removed = True

        qbt = ExistingPrimaryQbt()
        try:
            MODULE.verify_media_integrity = MODULE.sha256_file
            planned = MODULE.build_plan(qbt)
            assert len(planned) == 1
            assert planned[0]["status"] == "apply", planned[0]["reason"]
            assert planned[0]["action"] == "move_remove_qbt"
            assert str(old_dir) in planned[0]["merge_sources"].split(";")
            actual_extras = {
                entry["path"] for entry in MODULE.cleanup_entries(planned[0]["cleanup_extras"])
            }
            expected_extras = {str(path) for path in extras}
            expected_extras.add(str(old_dir / "Final.Table.S01E06.mkv"))
            assert actual_extras == expected_extras, (actual_extras, expected_extras)
            applied = MODULE.apply_rows(qbt, planned)
            assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]["detail"]
            assert qbt.removed and len(qbt.move_calls) == 1
            assert qbt.move_calls[0][0] == source
            assert qbt.move_calls[0][1].is_file()
            destination_dir = Path(planned[0]["destination_dir"])
            assert (destination_dir / source.name).read_bytes() == b"qbt episode five"
            assert len(list(destination_dir.glob("*.mkv"))) == 11
            assert not old_dir.exists() and not alias_dir.exists()
            assert all(not path.exists() for path in extras)
            assert not extras_dir.exists()
            assert MODULE.verify_rows(qbt, planned, applied) == 0
        finally:
            MODULE.verify_media_integrity = original_integrity
            MODULE.rule_for = original_rule_for
            MODULE.EASTERN_STAGING, MODULE.EASTERN_FINAL = original_roots

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        western_staging = base / "_ws2sort"
        western_final = base / "_ws"
        western_staging.mkdir()
        western_final.mkdir()
        existing_dir = western_staging / "Sample Series S01 2026 [1Ew0]"
        existing_dir.mkdir()
        existing_episode = existing_dir / "Sample.Series.S01E01.MeGusta.mkv"
        existing_episode.write_bytes(bytes(300))
        source_root = base / "download" / "Sample Series S01 batch"
        source_root.mkdir(parents=True)
        source_one = source_root / "Sample.Series.S01E01.mkv"
        source_two = source_root / "Sample.Series.S01E02.mkv"
        extra_name = "Extras/[Judas] Sample Series - NCOP01.mkv"
        source_extra = source_root / extra_name
        source_extra.parent.mkdir(parents=True)
        source_one.write_bytes(bytes(700))
        source_two.write_bytes(bytes(800))
        source_extra.write_bytes(bytes(90))
        batch_entries = [
            {"name": source_one.name, "size": source_one.stat().st_size, "priority": 1},
            {"name": source_two.name, "size": source_two.stat().st_size, "priority": 1},
            {"name": extra_name, "size": source_extra.stat().st_size, "priority": 1},
        ]
        original_western_final = MODULE.WESTERN_FINAL
        original_rule_for = MODULE.rule_for
        MODULE.WESTERN_FINAL = western_final
        batch_rule = MODULE.Rule(
            "sample_series", "live_action_episode", western_staging,
            "Sample Series", ("Sample Series",), 1, 1, year=2026, total=12,
        )
        MODULE.rule_for = lambda _client, _info, _source: batch_rule

        class MultiVideoEpisodeQbt:
            def __init__(self) -> None:
                self.content = source_root
                self.removed = False

            @staticmethod
            def _row(content: Path) -> dict[str, object]:
                return {
                    "hash": "sample-batch",
                    "name": "Sample Series S01 batch",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(content.parent),
                    "content_path": str(content),
                }

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed:
                    return []
                if torrent_hash not in (None, "sample-batch"):
                    return []
                return [self._row(self.content)]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return batch_entries

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                location.mkdir(parents=True, exist_ok=True)
                for entry in batch_entries:
                    old = self.content / str(entry["name"])
                    target = location / str(entry["name"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    old.rename(target)
                if self.content.is_dir() and not any(self.content.iterdir()):
                    self.content.rmdir()
                self.content = location

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        try:
            qbt = MultiVideoEpisodeQbt()
            planned = MODULE.build_plan(qbt)
            assert len(planned) == 1
            assert planned[0]["status"] == "apply", planned[0]["reason"]
            assert planned[0]["action"] == "merge_qbt_batch"
            keepers = json.loads(planned[0]["batch_keeper_plan"])
            assert [(item["episode"], item["origin"]) for item in keepers] == [
                (1, "existing"), (2, "qbt"),
            ]
            assert MODULE.cleanup_entries(planned[0]["cleanup_extras"]) == []
            original_integrity = MODULE.verify_media_integrity
            MODULE.verify_media_integrity = MODULE.sha256_file
            try:
                applied = MODULE.apply_rows(qbt, planned)
                assert applied[0]["result"] == "merged_qbt_batch_and_qbt_removed", applied[0]
                assert qbt.removed
                target = Path(planned[0]["destination_dir"])
                assert (target / existing_episode.name).read_bytes() == bytes(300)
                assert (target / source_two.name).read_bytes() == bytes(800)
                assert (target / extra_name).read_bytes() == bytes(90)
                assert not source_one.exists() and not source_two.exists()
                assert not source_extra.exists()
                assert not existing_dir.exists()
                assert MODULE.verify_rows(qbt, planned, applied) == 0

                all_qbt_western_staging = base / "all_qbt_ws2sort"
                all_qbt_western_final = base / "all_qbt_ws"
                all_qbt_western_staging.mkdir()
                all_qbt_western_final.mkdir()
                MODULE.WESTERN_FINAL = all_qbt_western_final
                batch_rule = MODULE.Rule(
                    "sample_series_all_qbt", "live_action_episode", all_qbt_western_staging,
                    "Sample Series", ("Sample Series",), 1, 1, year=2026, total=12,
                )
                all_qbt_existing_dir = all_qbt_western_staging / "Sample Series S01 2025 [1Ew0]"
                all_qbt_existing_dir.mkdir()
                old_episode = all_qbt_existing_dir / "[ToonsHub] Sample Series S01E01.mkv"
                old_episode.write_bytes(bytes(300))
                all_qbt_root = base / "all_qbt_download" / "Sample Series S01 all qB wins"
                all_qbt_root.mkdir(parents=True)
                all_qbt_one = all_qbt_root / "[SubsPlease] Sample Series S01E01.mkv"
                all_qbt_two = all_qbt_root / "[SubsPlease] Sample Series S01E02.mkv"
                all_qbt_extra = all_qbt_root / "Extras" / "[Judas] Sample Series - NCOP01.mkv"
                all_qbt_extra.parent.mkdir()
                all_qbt_one.write_bytes(bytes(700))
                all_qbt_two.write_bytes(bytes(800))
                all_qbt_extra.write_bytes(bytes(90))
                batch_entries = [
                    {"name": path.relative_to(all_qbt_root).as_posix(), "size": path.stat().st_size, "priority": 1}
                    for path in (all_qbt_one, all_qbt_two, all_qbt_extra)
                ]
                source_root = all_qbt_root
                all_qbt = MultiVideoEpisodeQbt()
                all_qbt_plan = MODULE.build_plan(all_qbt)
                assert len(all_qbt_plan) == 1
                assert all_qbt_plan[0]["status"] == "apply", all_qbt_plan[0]["reason"]
                assert all_qbt_plan[0]["action"] == "merge_qbt_batch"
                assert {item["origin"] for item in json.loads(all_qbt_plan[0]["batch_keeper_plan"])} == {"qbt"}
                assert MODULE.cleanup_entries(all_qbt_plan[0]["cleanup_extras"]) == [
                    {"path": str(old_episode), "size": old_episode.stat().st_size, "sha256": MODULE.sha256_file(old_episode)}
                ]
            finally:
                MODULE.verify_media_integrity = original_integrity
        finally:
            MODULE.rule_for = original_rule_for
            MODULE.WESTERN_FINAL = original_western_final

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        western_staging = base / "_ws2sort"
        western_final = base / "_ws"
        western_staging.mkdir()
        western_final.mkdir()
        existing_dir = western_staging / "Sheriff Country S01 [1-2of_w0]"
        existing_dir.mkdir()
        for episode in (1, 2):
            (existing_dir / f"Sheriff.Country.S01E{episode:02d}.720p.x265-MeGusta.mkv").write_bytes(
                bytes([episode]) * 300
            )
        source_root = western_staging / "Sheriff.Country.S01.ITA.ENG.1080p.DLMux.AAC.x265-Pir8"
        source_root.mkdir()
        source_paths = [
            source_root / f"Sheriff.Country.1x{episode:02d}.ITA.ENG.1080p.DLMux.AAC.x265-Pir8.mkv"
            for episode in range(1, 4)
        ]
        for episode, path in enumerate(source_paths, 1):
            path.write_bytes(bytes([episode + 10]) * 700)
        sheriff_entries = [
            {"name": f"{source_root.name}/{path.name}", "size": path.stat().st_size, "priority": 1}
            for path in source_paths
        ]
        original_western_final = MODULE.WESTERN_FINAL
        original_rule_for = MODULE.rule_for
        MODULE.WESTERN_FINAL = western_final
        sheriff_rule = MODULE.Rule(
            "sheriff_country", "live_action_episode", western_staging,
            "Sheriff Country", ("Sheriff Country",), 1, 1, year=2025, total=3,
        )
        MODULE.rule_for = lambda _client, _info, _source: sheriff_rule

        class SheriffCountryBatchQbt:
            def __init__(self) -> None:
                self.moved_to: Path | None = None
                self.removed = False

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "sheriff-batch"):
                    return []
                content = self.moved_to or source_root
                return [{
                    "hash": "sheriff-batch",
                    "name": "Sheriff Country - S01 (2025-2026) 1080p DLMux x265 ita eng AAC Sub ita eng[Pir8]",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(content.parent),
                    "content_path": str(content),
                }]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return sheriff_entries

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                location.mkdir(parents=True, exist_ok=True)
                target = location / source_root.name
                source_root.rename(target)
                self.moved_to = target

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        try:
            qbt = SheriffCountryBatchQbt()
            planned = MODULE.build_plan(qbt)
            assert len(planned) == 1
            assert planned[0]["status"] == "apply", planned[0]["reason"]
            assert planned[0]["action"] == "merge_qbt_batch"
            assert Path(planned[0]["destination_dir"]).parent == western_final
            assert planned[0]["rename_from"] == str(existing_dir)
            assert str(source_root) not in planned[0]["merge_sources"].split(";")
            keepers = json.loads(planned[0]["batch_keeper_plan"])
            assert [(item["episode"], item["origin"]) for item in keepers] == [
                (1, "existing"), (2, "existing"), (3, "qbt"),
            ]
            original_integrity = MODULE.verify_media_integrity
            verified_names: list[str] = []

            def tracked_verify(path: Path) -> str:
                verified_names.append(Path(path).name)
                return hashlib.sha256(Path(path).read_bytes()).hexdigest()

            MODULE.verify_media_integrity = tracked_verify
            try:
                applied = MODULE.apply_rows(qbt, planned)
                assert applied[0]["result"] == "merged_qbt_batch_and_qbt_removed", applied[0]
                assert qbt.removed
                assert verified_names == [], (
                    "folder consolidation must hash-check existing keepers and unique qB episodes, "
                    "not full-decode them"
                )
                assert source_paths[0].name not in verified_names
                assert source_paths[1].name not in verified_names
                assert source_paths[2].name not in verified_names, "unique batch episode must not full-decode"
                destination_dir = Path(planned[0]["destination_dir"])
                assert len(list(destination_dir.glob("*.mkv"))) == 3
                assert (destination_dir / source_paths[2].name).is_file()
                assert not (destination_dir / source_root.name).exists()
                assert not source_root.exists()
                assert not existing_dir.exists()
                assert MODULE.verify_rows(qbt, planned, applied) == 0
            finally:
                MODULE.verify_media_integrity = original_integrity
        finally:
            MODULE.rule_for = original_rule_for
            MODULE.WESTERN_FINAL = original_western_final
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "Vlad.Love.S01E01.mkv"
        source.write_bytes(b"episode")
        destination_dir = root / "Vlad Love S01 [12Ew0]"

        class CompletedBatchQbt:
            def __init__(self) -> None:
                self.removed = False

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "vlad-love"):
                    return []
                return [{
                    "hash": "vlad-love",
                    "name": "Vlad Love full batch",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(root),
                    "content_path": str(source),
                }]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": source.name, "size": len(b"episode"), "priority": 1}]

        qbt = CompletedBatchQbt()
        original_batch_move = MODULE.apply_qbt_batch_move

        def apply_batch(_client: object, _row: dict[str, str], _info: dict[str, object]) -> list[dict[str, object]]:
            qbt.removed = True
            destination_dir.mkdir()
            destination = destination_dir / source.name
            source.rename(destination)
            return [{"destination": str(destination), "sha256": "verified"}]

        MODULE.apply_qbt_batch_move = apply_batch
        try:
            row = {
                "status": "apply",
                "action": "move_remove_qbt",
                "hash": "vlad-love",
                "source": str(source),
                "source_size": str(len(b"episode")),
                "destination_dir": str(destination_dir),
                "batch_members": json.dumps([{
                    "name": source.name,
                    "source": str(source),
                    "destination": str(destination_dir / source.name),
                    "size": len(b"episode"),
                }]),
                "cleanup_extras": "[]",
                "batch_cleanup_dirs": "[]",
                "merge_sources": "",
            }
            applied = MODULE.apply_rows(qbt, [row])
            assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]
            assert qbt.removed and (destination_dir / source.name).is_file()
        finally:
            MODULE.apply_qbt_batch_move = original_batch_move

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        destination_dir = root / "Seitokai S01 [11of12Ew0]=check"
        destination_dir.mkdir()
        keeper = destination_dir / "Even.the.Student.Council.S01E11.mkv"
        keeper.write_bytes(b"verified keeper")
        duplicate = destination_dir / "Even.the.Student.Council.S01E08.duplicate.mkv"
        duplicate.write_bytes(b"larger duplicate")
        keeper_hash = hashlib.sha256(keeper.read_bytes()).hexdigest()
        duplicate_hash = hashlib.sha256(duplicate.read_bytes()).hexdigest()

        class ExistingKeeperQbt:
            def __init__(self) -> None:
                self.removed = False

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "student-council-e11"):
                    return []
                return [{
                    "hash": "student-council-e11",
                    "name": keeper.name,
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(destination_dir),
                    "content_path": str(keeper),
                    "size": keeper.stat().st_size,
                }]

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": keeper.name, "size": keeper.stat().st_size, "priority": 1}]

            @staticmethod
            def set_location(_torrent_hash: str, location: Path) -> None:
                assert location == destination_dir

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        row = {
            "status": "apply",
            "action": "move_remove_qbt",
            "hash": "student-council-e11",
            "source": str(keeper),
            "source_size": str(keeper.stat().st_size),
            "destination_dir": str(destination_dir),
            "destination": str(keeper),
            "rename_from": "",
            "cleanup_path": "",
            "cleanup_extras": json.dumps([
                {"path": str(keeper), "size": keeper.stat().st_size, "sha256": keeper_hash},
                {"path": str(duplicate), "size": duplicate.stat().st_size, "sha256": duplicate_hash},
            ]),
            "merge_plan": "",
            "merge_sources": "",
            "batch_members": "[]",
            "batch_cleanup_dirs": "[]",
        }
        original_integrity = MODULE.verify_media_integrity
        original_sleep = MODULE.time.sleep
        MODULE.verify_media_integrity = MODULE.sha256_file
        MODULE.time.sleep = lambda _seconds: None
        try:
            qbt = ExistingKeeperQbt()
            applied = MODULE.apply_rows(qbt, [row])
            assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]
            assert qbt.removed and keeper.is_file() and not duplicate.exists()
            assert MODULE.verify_rows(qbt, [row], applied) == 0
        finally:
            MODULE.verify_media_integrity = original_integrity
            MODULE.time.sleep = original_sleep

    rename_requests: list[tuple[str, dict[str, object]]] = []

    class RenameFileResponse:
        @staticmethod
        def read() -> bytes:
            return b"Ok."

    rename_client = MODULE.QbtClient()
    rename_client.req = lambda endpoint, values=None: (
        rename_requests.append((endpoint, dict(values or {}))) or RenameFileResponse()
    )
    rename_client.rename_file("cops-s13e14", "release/video.mkv", "video.mkv")
    assert rename_requests == [(
        "/api/v2/torrents/renameFile",
        {"hash": "cops-s13e14", "oldPath": "release/video.mkv", "newPath": "video.mkv"},
    )]

    original_western_final = MODULE.WESTERN_FINAL
    try:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            canonical_staging = root / "library" / "_ws2sort"
            MODULE.WESTERN_FINAL = root / "library" / "_ws"
            season = canonical_staging / "All New Traffic Cops, Traffic Cops S13 2025 [-2,4,27-30,35of_w0]"
            season.mkdir(parents=True)
            for episode in (1, 2, 4, 27, 28, 29, 30, 35):
                (season / f"All.New.Traffic.Cops.S13E{episode:02}.mkv").write_bytes(b"episode")
            source_root = root / "incoming" / "Downloads" / "_ws2sort"
            source_dir = source_root / "Cops S13 [14-14of_w0]" / "All.New.Traffic.Cops.S13E14[TGx]"
            source_dir.mkdir(parents=True)
            source = source_dir / "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY.mkv"
            source.write_bytes(b"new episode")
            assert MODULE.ws_root_for(source) == canonical_staging
            rule = MODULE.existing_library_episode_rule(
                {}, source, "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY",
            )
            assert rule is not None and rule.root == canonical_staging, rule
            destination_dir, _, rename_from, _, _ = MODULE.destination_for(rule, source)
            assert destination_dir.parent == canonical_staging
            assert rename_from == season
    finally:
        MODULE.WESTERN_FINAL = original_western_final
        MODULE.existing_season_folders.cache_clear()

    with tempfile.TemporaryDirectory() as temp:
        save_path = Path(temp) / "Cops S13 [14-14of_w0]"
        release_dir = save_path / "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY[TGx]"
        release_dir.mkdir(parents=True)
        source = release_dir / "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY.mkv"
        source.write_bytes(b"verified media payload")
        media_size = source.stat().st_size
        destination_dir = Path(temp) / "canonical" / "All New Traffic Cops, Traffic Cops S13 2025 [-2,4,14,27-30,35of_w0]"
        destination_dir.mkdir(parents=True)
        txt_files = [release_dir / "source.txt", release_dir / "tracker.txt"]
        for path in txt_files:
            path.write_bytes(b"x")
        destination = destination_dir / source.name

        class NestedSingleVideoQbt:
            def __init__(self) -> None:
                self.removed = False
                self.rename_calls: list[tuple[str, str]] = []
                self.video_path = source
                self.save_path = save_path
                self.content_path = release_dir

            def info(self, torrent_hash: str | None = None) -> list[dict[str, object]]:
                if self.removed or torrent_hash not in (None, "cops-s13e14"):
                    return []
                return [{
                    "hash": "cops-s13e14",
                    "name": "All.New.Traffic.Cops.S13E14.HDTV.x264-TORRENTGALAXY",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(self.save_path),
                    "content_path": str(self.content_path),
                    "size": media_size,
                }]

            def files(self, _torrent_hash: str) -> list[dict[str, object]]:
                if self.removed:
                    return []
                rows = [{
                    "name": str(self.video_path.relative_to(self.save_path)),
                    "size": self.video_path.stat().st_size,
                    "priority": 1,
                }]
                rows.extend({
                    "name": str(path.relative_to(self.save_path)),
                    "size": path.stat().st_size,
                    "priority": 0,
                } for path in txt_files if path.exists())
                return rows

            def rename_file(self, _torrent_hash: str, old_path: str, new_path: str) -> None:
                self.rename_calls.append((old_path, new_path))
                old = self.save_path / old_path
                new = self.save_path / new_path
                old.rename(new)
                self.video_path = new

            def set_location(self, _torrent_hash: str, location: Path) -> None:
                for path in [self.video_path, *[item for item in txt_files if item.exists()]]:
                    relative = path.relative_to(self.save_path)
                    target = location / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    path.rename(target)
                    if path == self.video_path:
                        self.video_path = target
                    else:
                        txt_files[txt_files.index(path)] = target
                self.save_path = location
                self.content_path = location

            def delete(self, _torrent_hash: str, delete_files: bool) -> None:
                assert delete_files is False
                self.removed = True

        qbt = NestedSingleVideoQbt()
        row = {
            "status": "apply",
            "action": "move_remove_qbt",
            "hash": "cops-s13e14",
            "source": str(source),
            "source_size": str(media_size),
            "destination_dir": str(destination_dir),
            "destination": str(destination),
            "rename_from": "",
            "cleanup_path": "",
            "cleanup_extras": MODULE.cleanup_snapshot(txt_files),
            "merge_plan": "",
            "merge_sources": "",
            "batch_members": "[]",
            "batch_cleanup_dirs": "[]",
        }
        original_integrity = MODULE.verify_media_integrity
        original_sleep = MODULE.time.sleep
        MODULE.verify_media_integrity = MODULE.sha256_file
        MODULE.time.sleep = lambda _seconds: None
        try:
            applied = MODULE.apply_rows(qbt, [row])
            assert applied[0]["result"] == "moved_and_qbt_removed", applied[0]
            assert qbt.rename_calls == [(
                str(source.relative_to(save_path)), destination.name,
            )]
            assert qbt.removed and destination.is_file() and not source.exists()
            assert all(not path.exists() for path in txt_files)
            assert not release_dir.exists()
            assert MODULE.verify_rows(qbt, [row], applied) == 0
        finally:
            MODULE.verify_media_integrity = original_integrity
            MODULE.time.sleep = original_sleep

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final_root, staging_root, qbt_root = base / "_as", base / "_as-new", base / "download"
        for root in (final_root, staging_root, qbt_root):
            root.mkdir()
        season = final_root / (
            "The World's Strongest Witch, Sekai Saikyou no Majo, Sekamajo S01 2026 [12Ew0]"
        )
        season.mkdir()
        existing_episode = None
        for episode in range(1, 13):
            path = season / f"[ASW] The World's Strongest Witch - {episode:02d} [1080p HEVC].mkv"
            path.write_bytes(bytes([episode]) * 100)
            if episode == 12:
                existing_episode = path
        assert existing_episode is not None
        source = qbt_root / "[Judas] Sekamajo - S01E12.mkv"
        source.write_bytes(b"Judas is more than 10% smaller, but the title is shortened")
        rule = MODULE.Rule(
            "sekamajo_s01", "anime_episode", staging_root,
            "The World's Strongest Witch, Sekai Saikyou no Majo, Sekamajo",
            ("The World's Strongest Witch", "Sekai Saikyou no Majo, Hajimemashita", "Sekamajo"),
            1, 12, year=2026,
        )

        class ShortJudasQbt:
            @staticmethod
            def info(_torrent_hash: str | None = None) -> list[dict[str, object]]:
                row = {
                    "hash": "short-judas-sekamajo-e12",
                    "name": "[Judas] Sekamajo - S01E12",
                    "progress": 1,
                    "amount_left": 0,
                    "save_path": str(qbt_root),
                    "content_path": str(source),
                }
                return [row] if _torrent_hash in (None, row["hash"]) else []

            @staticmethod
            def files(_torrent_hash: str) -> list[dict[str, object]]:
                return [{"name": source.name, "size": source.stat().st_size, "priority": 1}]

        old_roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        old_rule_for = MODULE.rule_for
        old_load_library_index = MODULE.load_library_index
        old_integrity = MODULE.verify_media_integrity
        old_alias_rows = MODULE.manual_alias_rows
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final_root, staging_root
        MODULE.rule_for = lambda _client, _info, _source: rule
        MODULE.load_library_index = lambda *_args: 0
        MODULE.verify_media_integrity = MODULE.sha256_file
        MODULE.manual_alias_rows = lambda: []
        MODULE.reset_library_index()
        try:
            planned = MODULE.build_plan(ShortJudasQbt())
            assert len(planned) == 1, planned
            row = planned[0]
            assert row["action"] == "delete_qbt_duplicate", row
            assert row["destination_dir"] == str(season), row
            assert row["cleanup_path"] == str(existing_episode), row
            assert not row["rename_from"] and not row["merge_sources"] and not row["merge_plan"], row
            assert row["merge_count"] == "0", row
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots
            MODULE.rule_for = old_rule_for
            MODULE.load_library_index = old_load_library_index
            MODULE.verify_media_integrity = old_integrity
            MODULE.manual_alias_rows = old_alias_rows
            MODULE.reset_library_index()
            MODULE.existing_season_folders.cache_clear()

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        final_root, staging_root, qbt_root = base / "_as", base / "_as-new", base / "download"
        for root in (final_root, staging_root, qbt_root):
            root.mkdir()
        season = staging_root / (
            "Mahou no Shimai Lulutto Lilly, Magical Sisters LuluttoLilly S01 2026 [21of24Ew0]=check"
        )
        season.mkdir()
        for episode in range(1, 22):
            path = season / f"[ASW] Mahou no Shimai Lulutto Lilly - {episode:02d} [1080p HEVC].mkv"
            path.write_bytes(bytes([episode]) * 100)
        infos: list[dict[str, object]] = []
        files_by_hash: dict[str, dict[str, object]] = {}
        for episode in (22, 23):
            torrent_hash = f"lulutto-e{episode}"
            source = qbt_root / f"Magical.Sisters.LuluttoLilly.S01E{episode:02d}.mkv"
            source.write_bytes(bytes([episode]) * 120)
            infos.append({
                "hash": torrent_hash,
                "name": f"Magical Sisters LuluttoLilly S01E{episode:02d}",
                "progress": 1,
                "amount_left": 0,
                "save_path": str(qbt_root),
                "content_path": str(source),
            })
            files_by_hash[torrent_hash] = {
                "name": source.name, "size": source.stat().st_size, "priority": 1,
            }

        class LuluttoQbt:
            @staticmethod
            def info(_torrent_hash: str | None = None) -> list[dict[str, object]]:
                if _torrent_hash is None:
                    return infos
                return [row for row in infos if row["hash"] == _torrent_hash]

            @staticmethod
            def files(torrent_hash: str) -> list[dict[str, object]]:
                return [files_by_hash[torrent_hash]]

        old_roots = MODULE.ANIME_FINAL, MODULE.ANIME_STAGING
        old_rule_for = MODULE.rule_for
        old_load_library_index = MODULE.load_library_index
        old_integrity = MODULE.verify_media_integrity
        old_alias_rows = MODULE.manual_alias_rows
        MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = final_root, staging_root
        MODULE.rule_for = lambda _client, info, _source: MODULE.Rule(
            "lulutto_lilly_s01", "anime_episode", staging_root,
            "Mahou no Shimai Lulutto Lilly, Magical Sisters LuluttoLilly",
            ("Mahou no Shimai Lulutto Lilly", "Magical Sisters LuluttoLilly"),
            1, int(str(info["name"])[-2:]), year=2026, total=24,
        )
        MODULE.load_library_index = lambda *_args: 0
        MODULE.verify_media_integrity = MODULE.sha256_file
        MODULE.manual_alias_rows = lambda: []
        MODULE.reset_library_index()
        try:
            planned = MODULE.build_plan(LuluttoQbt())
            assert len(planned) == 2, planned
            destinations = {row["destination_dir"] for row in planned}
            assert len(destinations) == 1, [row["destination_dir"] for row in planned]
            destination = Path(next(iter(destinations)))
            assert destination.name.endswith("S01 2026 [23of24Ew0]=check"), destination
            merging = [row for row in planned if row["merge_plan"]]
            assert len(merging) == 1, [(row["qbt_name"], row["merge_count"]) for row in planned]
            assert merging[0]["merge_count"] == "21", merging[0]
            assert len(merging[0]["merge_plan"].split("|")) == 21, merging[0]
            for row in planned:
                if row is not merging[0]:
                    assert not row["rename_from"] and not row["merge_sources"], row
                    assert row["merge_count"] == "0", row
        finally:
            MODULE.ANIME_FINAL, MODULE.ANIME_STAGING = old_roots
            MODULE.rule_for = old_rule_for
            MODULE.load_library_index = old_load_library_index
            MODULE.verify_media_integrity = old_integrity
            MODULE.manual_alias_rows = old_alias_rows
            MODULE.reset_library_index()
            MODULE.existing_season_folders.cache_clear()

    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        old_anime_final = MODULE.ANIME_FINAL
        old_western_movie_root = MODULE.WESTERN_MOVIE_ROOT
        old_eastern_movie_root = MODULE.EASTERN_MOVIE_ROOT
        MODULE.ANIME_FINAL = base / "anime"
        MODULE.WESTERN_MOVIE_ROOT = base / "western"
        MODULE.EASTERN_MOVIE_ROOT = base / "eastern"
        sequel_folder = MODULE.WESTERN_MOVIE_ROOT / "_wSequels" / "Spider-Man 2026 Brand New Day [w0]"
        sequel_folder.mkdir(parents=True)
        jackass_folder = MODULE.WESTERN_MOVIE_ROOT / "_w2007" / "jackass 2 5 2007 [w0]"
        jackass_folder.mkdir(parents=True)
        MODULE.reset_library_index()
        routes = (
            ("Ad.Astra.2019.HDRip", "western", "Ad Astra 2019"),
            ("Anatomy Of A Fall (2023) FRENCH", "western", "Anatomy of a Fall, Anatomie d'une chute 2023"),
            ("Ballerina From the World of John Wick 2025", "western", "Ballerina, From the World of John Wick 2025"),
            ("Beavis.and.Butthead.Do.the.Universe.2022", "anime", "Beavis and Butt-Head Do the Universe 2022"),
            ("Borat.2.Subsequent.Moviefilm.2020", "western", "Borat Subsequent Moviefilm 2020"),
            ("Fools.Gold.2008", "western", "Fool's Gold 2008"),
            ("Indiana Jones And The Dial Of Destiny (2023)", "western", "Indiana Jones and the Dial of Destiny 2023"),
            ("Jackass.The.Movie.2002", "western", "Jackass The Movie 2002"),
            ("Jackass.2.5.2007.iNTERNAL.WEB.h264-ELEVATE", "western", "Jackass 2.5 2007"),
            ("The Kissing Booth 2018 720p WEB-HD 750 MB - iExTV", "western_sequels", "The Kissing Booth 2018"),
            ("Jurassic World Rebirth 2025", "western", "Jurassic World Rebirth 2025"),
            ("La.Haine.1995", "western", "La Haine 1995"),
            ("Portrait of A Lady on Fire.2019", "western", "Portrait of a Lady on Fire 2019"),
            (
                "The Further Mis-Adventures of Cliff Booth Movie 2026",
                "western_sequels",
                "The Further Mis-Adventures of Cliff Booth 2026",
            ),
            ("Spider-Man Brand New Day 2026 576p WEBRip x265-SSN", "western_sequels", "Spider-Man Brand New Day 2026"),
            ("Star Wars The Mandalorian And Grogu 2026", "western", "Star Wars The Mandalorian and Grogu 2026"),
            ("Superman 2025", "western", "Superman 2025"),
            ("The Naked Gun 2025", "western", "The Naked Gun 2025"),
            ("The.Secret.of.NIMH.1982", "anime", "The Secret of NIMH 1982"),
            (
                "The 8-Year Engagement (2017)",
                "eastern",
                "The 8-Year Engagement, 8 Nen Goshi no Hanayome",
            ),
            (
                "The Raid (2026) HQ HDRip 1080p x264 Tam Tel Hin Man ESub",
                "eastern",
                "The Raid",
            ),
        )
        try:
            for title, category, display in routes:
                source = base / "downloads" / f"{title}.mkv"
                rule = MODULE.rule_for(None, {"name": title}, source)
                assert rule is not None, title
                expected_kind = {
                    "anime": "anime_movie",
                    "eastern": "eastern_movie",
                }.get(category, "western_movie_existing")
                assert rule.kind == expected_kind, rule
                assert rule.display == display, rule
                if category == "anime":
                    assert rule.root == MODULE.ANIME_FINAL, rule
                elif category == "eastern":
                    assert rule.root == MODULE.EASTERN_MOVIE_ROOT, rule
                    destination, _, rename_from, _, _ = MODULE.destination_for(rule, source)
                    expected_destination = (
                        MODULE.EASTERN_MOVIE_ROOT / "The Raid 2026 [w0]"
                        if display == "The Raid"
                        else MODULE.EASTERN_MOVIE_ROOT / (
                            "The 8-Year Engagement, 8 Nen Goshi no Hanayome 2017 [w0]=raw"
                        )
                    )
                    assert destination == expected_destination, destination
                    assert rename_from is None, rename_from
                elif category == "western_sequels":
                    expected_root = sequel_folder if display.startswith("Spider-Man") else (
                        MODULE.WESTERN_MOVIE_ROOT / "_wSequels" / f"{display} [w0]"
                    )
                    assert rule.root == expected_root, rule
                else:
                    expected_root = jackass_folder if display == "Jackass 2.5 2007" else (
                        MODULE.WESTERN_MOVIE_ROOT / f"_w{rule.year}" / f"{display} [w0]"
                    )
                    assert rule.root == expected_root, rule

            for alias_title in (
                "The 8-Year Engagement (2017)",
                "The 8-Year-Old Bride (2017)",
                "8 Nen Goshi no Hanayome (2017)",
            ):
                alias_rule = MODULE.rule_for(
                    None,
                    {"name": alias_title},
                    base / "downloads" / f"{alias_title}.mkv",
                )
                assert alias_rule is not None and alias_rule.kind == "eastern_movie", alias_rule
                assert alias_rule.display == "The 8-Year Engagement, 8 Nen Goshi no Hanayome", alias_rule

            eastern_release = MODULE.EASTERN_MOVIE_ROOT / (
                "The 8-Year Engagement (2017) [BluRay] [1080p] [YTS.AM]"
            )
            eastern_release.mkdir(parents=True)
            eastern_source = eastern_release / (
                "The.8-Year.Engagement.2017.1080p.BluRay.x264-[YTS.AM].mp4"
            )
            eastern_source.write_bytes(b"verified eastern film")
            eastern_rule = MODULE.rule_for(
                None,
                {"name": "The 8-Year Engagement (2017)"},
                eastern_source,
            )
            assert eastern_rule is not None and eastern_rule.kind == "eastern_movie", eastern_rule
            destination, _, rename_from, _, _ = MODULE.destination_for(eastern_rule, eastern_source)
            assert destination == MODULE.EASTERN_MOVIE_ROOT / (
                "The 8-Year Engagement, 8 Nen Goshi no Hanayome 2017 [w0]=raw"
            ), destination
            assert rename_from == eastern_release, rename_from

            year_root = MODULE.WESTERN_MOVIE_ROOT / "_w2025"
            source = base / "downloads" / "Ballerina From the World of John Wick 2025.mkv"
            source.parent.mkdir()
            source.write_bytes(b"same verified media")
            exact_folder = year_root / "Ballerina From the World of John Wick 2025 [w0]"
            exact_folder.mkdir(parents=True)
            (exact_folder / source.name).write_bytes(source.read_bytes())
            alternate_folder = year_root / "Ballerina 2025 [wX]"
            alternate_folder.mkdir()
            (alternate_folder / "Ballerina.2025.720p.mkv").write_bytes(b"alternate encode")
            rule = MODULE.known_completed_film_rule(
                "Ballerina From the World of John Wick 2025", source,
            )
            assert rule is not None and rule.root == exact_folder, rule

            anatomy_source = base / "downloads" / (
                "Anatomy.Of.A.Fall.2023.FRENCH.ENSUB.720p.WEBRip.x264.AAC-WORLD.mp4"
            )
            anatomy_source.write_bytes(b"same french movie")
            anatomy_folder = MODULE.WESTERN_MOVIE_ROOT / "_w2023" / (
                "Anatomy of A Fall 2023 FRENCH ENSUB WORLD [w0]"
            )
            anatomy_folder.mkdir(parents=True)
            (anatomy_folder / anatomy_source.name).write_bytes(anatomy_source.read_bytes())
            rule = MODULE.rule_for(
                None,
                {"name": "Anatomy Of A Fall (2023) FRENCH.ENSUB 720p WEBRip-WORLD"},
                anatomy_source,
            )
            assert rule is not None and rule.root == anatomy_folder, rule

            MODULE.ANIME_FINAL.mkdir()
            source = base / "downloads" / "Beavis.and.Butthead.Do.the.Universe.2022.HDRip.avi"
            source.write_bytes(b"exact animation media")
            exact_folder = MODULE.ANIME_FINAL / "Beavis And Butt-Head Do The Universe 2022 [w0]=dup0.8GB"
            exact_folder.mkdir()
            (exact_folder / source.name).write_bytes(source.read_bytes())
            alternate_folder = MODULE.ANIME_FINAL / "Beavis and Butthead Do the Universe 2022 [w0]=dup1.4GB"
            alternate_folder.mkdir()
            (alternate_folder / "Beavis.and.Butthead.Do.the.Universe.2022.1080p.mkv").write_bytes(
                b"alternate animation encode"
            )
            rule = MODULE.rule_for(
                None,
                {"name": "Beavis.and.Butthead.Do.the.Universe.2022.HDRip.XviD"},
                source,
            )
            assert rule is not None and rule.kind == "anime_movie_existing", rule
            assert rule.root == exact_folder, rule
            destination, _, _, _, _ = MODULE.destination_for(rule, source)
            assert destination == exact_folder, destination
            assert MODULE.known_completed_film_rule("Superman 2024", base / "Superman 2024.mkv") is None
            assert MODULE.known_completed_film_rule(
                "Superman 2025 S01E01", base / "Superman.2025.S01E01.mkv",
            ) is None
        finally:
            MODULE.ANIME_FINAL = old_anime_final
            MODULE.WESTERN_MOVIE_ROOT = old_western_movie_root
            MODULE.EASTERN_MOVIE_ROOT = old_eastern_movie_root
            MODULE.reset_library_index()

    print("PASS Kusuriya alias/numbering, title routing, coverage markers, qB hash selection and completed film routes")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, patch.object(
        sys.modules["media_integrity_gate"], "ROOT", Path(temp)
    ):
        if sys.argv[1:] == ["directory-cleanup"]:
            test_directory_cleanup_regressions()
        else:
            main()

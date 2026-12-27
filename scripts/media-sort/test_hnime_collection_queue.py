#!/usr/bin/env python3
"""Offline tests for the resumable HCollection plan queue."""

from __future__ import annotations

import io
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("hnime_collection_queue.py")
SPEC = importlib.util.spec_from_file_location("hnime_collection_queue_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class HnimeQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.canonical = self.root / "sshflashtor" / "_hnime"
        self.legacy = self.root / "sshhlashtor" / "_hnime"
        self.canonical.mkdir(parents=True)
        self.legacy.mkdir(parents=True)
        self.db = self.root / "state" / "hnime.sqlite"
        self.preflight_calls: list[tuple[tuple[str, ...], bool]] = []

        def preflight(paths, write=False):
            self.preflight_calls.append((tuple(str(path) for path in paths), write))
            return []

        self.preflight = preflight

    def tearDown(self) -> None:
        self.temp.cleanup()

    def torrent(
        self,
        *,
        name: str,
        digest: str,
        folder: Path,
        sizes: tuple[int, ...] = (3, 4),
        progress: float = 1.0,
        amount_left: int = 0,
        tracker: str = "https://sukebei.nyaa.si/announce",
    ) -> dict:
        folder.mkdir(parents=True, exist_ok=True)
        files = []
        for index, size in enumerate(sizes, 1):
            filename = f"Episode={index}.mkv"
            (folder / filename).write_bytes(bytes([index]) * size)
            files.append({"name": filename, "size": size, "priority": 1})
        return {
            "hash": digest,
            "name": name,
            "state": "stalledUP" if progress == 1 else "downloading",
            "progress": progress,
            "amount_left": amount_left,
            "category": "HCollection",
            "tags": "",
            "tracker": tracker,
            "save_path": str(folder.parent),
            "content_path": str(folder),
            "files": files,
        }

    def torrent_with_filenames(
        self,
        *,
        name: str,
        digest: str,
        folder: Path,
        filenames: tuple[str, ...],
    ) -> dict:
        folder.mkdir(parents=True, exist_ok=True)
        files = []
        for index, filename in enumerate(filenames, 1):
            data = bytes([index]) * 5
            (folder / filename).write_bytes(data)
            files.append({"name": filename, "size": len(data), "priority": 1})
        return {
            "hash": digest,
            "name": name,
            "state": "stalledUP",
            "progress": 1.0,
            "amount_left": 0,
            "category": "HCollection",
            "tags": "",
            "tracker": "https://sukebei.nyaa.si/announce",
            "save_path": str(folder.parent),
            "content_path": str(folder),
            "files": files,
        }

    def snapshot(self, torrents: list[dict]) -> dict:
        return {"collection": "HCollection", "torrents": torrents}

    def plan(self, torrents: list[dict], *, limit: int = 50) -> dict:
        return MODULE.plan_snapshot(
            self.db,
            self.snapshot(torrents),
            batch_limit=limit,
            canonical_root=self.canonical,
            legacy_roots=[self.legacy],
            mount_preflight=self.preflight,
        )

    def json_plan(self, torrents: list[dict]) -> dict:
        return MODULE.plan_json_snapshot(
            self.snapshot(torrents),
            canonical_root=self.canonical,
            legacy_roots=[self.legacy],
            mount_preflight=self.preflight,
        )

    def test_numbered_mp4_batch_without_mkv(self) -> None:
        row = self.torrent_with_filenames(
            name="Show", digest="8" * 40,
            folder=self.legacy / "[Group] Show 01-02 [HS] [DVDRip 576p AVC AC3]",
            filenames=("Show - 01 [HS].mp4", "Show - 02 [HS].mp4"),
        )
        item = self.json_plan([row])["items"][0]
        self.assertEqual(item["state"], "pending", item["reason"])
        self.assertEqual(item["destinationPath"], str(self.canonical / "Show [2Ew0]"))
        self.assertEqual(MODULE._hnime_title("[Group] Show 01-02 [DVDRip 480p AVC AC3]"), "Show")

    def test_detached_siblings_preserve_episode_coverage(self) -> None:
        folder = self.canonical / "Lemon Hakusho [7Ew0]=unc"
        row = self.torrent_with_filenames(
            name="Lemon Hakusho", digest="6" * 40, folder=folder,
            filenames=("Lemon Hakusho - S01E01.mkv",),
        )
        for i in range(2, 8):
            (folder / f"Lemon Hakusho - S01E{i:02}.mkv").write_bytes(b"video")
        (folder / "Lemon Hakusho - S01E08.mkv").touch()
        item = self.json_plan([row])["items"][0]
        self.assertEqual(item["destinationPath"], str(folder))
        self.assertEqual(len(item["payload"]["destinations"][0]["members"]), 1)

    def test_resume_split_title_members(self) -> None:
        for name in ("Example [2Ew0]", "Example"):
            (self.canonical / name).mkdir()
        row = self.torrent_with_filenames(
            name="Example", digest="4" * 40, folder=self.canonical,
            filenames=("Example [2Ew0]/Example - 01.mkv", "Example/Example - 02.mkv"),
        )
        row["save_path"] = str(self.canonical)
        item = self.json_plan([row])["items"][0]
        self.assertEqual(item["state"], "pending", item["reason"])
        members = item["payload"]["destinations"][0]["members"]
        self.assertEqual([m["destination"] for m in members], [
            str(self.canonical / "Example [2Ew0]" / f"Example - {i:02}.mkv") for i in (1, 2)
        ])

    def test_json_entry_point_emits_exact_completed_item_without_database(self) -> None:
        torrent = self.torrent(
            name="1+2=Paradise", digest="a" * 40,
            folder=self.legacy / "1+2=Paradise", sizes=(5, 7),
        )
        active = self.torrent(
            name="Still downloading", digest="b" * 40,
            folder=self.legacy / "Still downloading", progress=0.5,
            amount_left=4,
        )

        result = self.json_plan([torrent, active])

        self.assertEqual(set(result), {"items"})
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(set(item), {
            "id", "title", "state", "reason", "sourcePath", "destinationPath",
            "destinationScope", "category", "sizeBytes", "payload",
        })
        self.assertEqual(item["state"], "pending")
        self.assertEqual(item["title"], "1+2=Paradise")
        self.assertEqual(item["sourcePath"], str(self.legacy / "1+2=Paradise"))
        self.assertEqual(item["destinationPath"],
                         str(self.canonical / "1+2=Paradise [2Ew0]"))
        self.assertEqual(item["destinationScope"], str(self.canonical))
        self.assertEqual(item["category"], "Hnime")
        self.assertEqual(item["sizeBytes"], 12)
        self.assertEqual(item["payload"]["qbt_hash"], "a" * 40)
        self.assertEqual(item["payload"]["save_path"], str(self.legacy))
        self.assertEqual(item["payload"]["canonical_root"], str(self.canonical))
        self.assertEqual(item["payload"]["manifest"], MODULE._row_files(torrent))
        self.assertEqual(item["payload"]["manifest_sha256"],
                         MODULE._sha256(MODULE._json_bytes(MODULE._row_files(torrent))))
        self.assertEqual(len(item["payload"]["destinations"]), 1)
        self.assertEqual(len(item["payload"]["destinations"][0]["members"]), 2)
        self.assertTrue(item["payload"]["detach_after_move"])
        self.assertFalse(self.db.exists())

    def test_json_entry_point_emits_all_completed_items_without_batch_limit(self) -> None:
        torrents = [
            self.torrent(
                name=f"Title {index:03d}", digest=f"{index:040x}",
                folder=self.legacy / f"Title {index:03d}", sizes=(1,),
            )
            for index in range(101)
        ]

        result = self.json_plan(torrents)

        self.assertEqual(len(result["items"]), 101)
        self.assertEqual({item["payload"]["qbt_hash"] for item in result["items"]},
                         {torrent["hash"] for torrent in torrents})

    def test_json_entry_point_holds_completed_manifest_overlapping_active(self) -> None:
        completed = self.torrent(
            name="Shared source", digest="c" * 40,
            folder=self.legacy / "Shared source", sizes=(5,),
        )
        active = {
            **completed,
            "hash": "d" * 40,
            "name": "Active duplicate reference",
            "state": "downloading",
            "progress": 0.5,
            "amount_left": 5,
        }

        result = self.json_plan([completed, active])

        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["state"], "held")
        self.assertIn("active torrent", result["items"][0]["reason"])
        self.assertEqual(result["items"][0]["payload"]["qbt_hash"], completed["hash"])

    def test_json_entry_point_holds_both_items_with_colliding_members(self) -> None:
        canonical = self.torrent(
            name="Shared [2Ew0]", digest="e" * 40,
            folder=self.canonical / "Shared", sizes=(5, 7),
        )
        legacy = self.torrent(
            name="Shared", digest="f" * 40,
            folder=self.legacy / "Shared", sizes=(5, 7),
        )

        result = self.json_plan([canonical, legacy])

        self.assertEqual(len(result["items"]), 2)
        self.assertTrue(all(item["state"] == "held" for item in result["items"]))
        self.assertTrue(all("destination" in item["reason"] and "collid" in item["reason"]
                            for item in result["items"]))

    def test_json_entry_point_detaches_regular_torrents_after_verification(self) -> None:
        regular = self.torrent(
            name="Regular", digest="9" * 40,
            folder=self.legacy / "Regular",
            tracker="https://nyaa.si/announce",
        )

        item = self.json_plan([regular])["items"][0]

        self.assertEqual(item["state"], "pending")
        self.assertTrue(item["payload"]["detach_after_move"])

    def test_legacy_queue_distinguishes_detach_order_by_tracker(self) -> None:
        sukebei = self.torrent(
            name="Sukebei mirror", digest="8" * 40,
            folder=self.legacy / "Sukebei mirror",
            tracker="http://sukebei.tracker.wf:8888/announce",
        )
        nyaa = self.torrent(
            name="Nyaa mirror", digest="7" * 40,
            folder=self.legacy / "Nyaa mirror",
            tracker="http://nyaa.tracker.wf:7777/announce",
        )

        items = self.plan([sukebei, nyaa])["new_items"]
        by_hash = {item["qbt_hash"]: item for item in items}

        self.assertEqual(by_hash["8" * 40]["operation"], "detach_keep_then_organize")
        self.assertEqual(by_hash["7" * 40]["operation"], "organize_then_qbt_remove_keep")

    def test_live_tracker_rotation(self) -> None:
        row = {"hash": "a" * 40, "tracker": "udp://general.invalid/announce"}
        snapshot = {"completed_torrents": [row]}
        with patch("builtins.print") as log:
            def fetch(endpoint, params):
                self.assertEqual(endpoint, "/api/v2/torrents/trackers")
                self.assertEqual(params, {"hash": row["hash"]})
                return [{"url": row["tracker"]}, {"url": "http://sukebei.tracker.wf:8888/announce"}]

            MODULE.resolve_live_trackers(snapshot, fetch)
            self.assertTrue(MODULE.is_sukebei_tracker(row["tracker"]))
            MODULE.resolve_live_trackers(snapshot, lambda *_: [
                {"url": "http://nyaa.tracker.wf/announce"},
                {"url": "http://sukebei.tracker.wf/announce"},
            ])
            self.assertFalse(MODULE.is_sukebei_tracker(row["tracker"]))
            log.assert_not_called()

    def test_json_cli_accepts_stdin_and_snapshot_file(self) -> None:
        torrent = self.torrent(
            name="CLI input", digest="8" * 40,
            folder=self.legacy / "CLI input", sizes=(3,),
        )
        snapshot_json = json.dumps(self.snapshot([torrent]))
        snapshot_file = self.root / "snapshot.json"
        snapshot_file.write_text(snapshot_json, encoding="utf-8")
        command = [
            "json-plan", "--canonical-root", str(self.canonical),
            "--legacy-root", str(self.legacy),
        ]
        for args, stdin in ((command, snapshot_json),
                            ([*command, "--snapshot", str(snapshot_file)], "")):
            output = io.StringIO()
            with patch("sys.stdin", io.StringIO(stdin)), patch("sys.stdout", output), \
                    patch.object(MODULE, "default_mount_preflight", self.preflight):
                result_code = MODULE._main(args)
            self.assertEqual(result_code, 0)
            decoded = json.loads(output.getvalue())
            self.assertEqual(len(decoded["items"]), 1)
            self.assertEqual(decoded["items"][0]["payload"]["qbt_hash"], torrent["hash"])

    def test_plan_is_stable_and_resumes_in_bounded_batches(self) -> None:
        large = self.torrent(name="Large", digest="b" * 40,
                             folder=self.legacy / "Large", sizes=(20, 20))
        small = self.torrent(name="Small", digest="a" * 40,
                             folder=self.legacy / "Small", sizes=(2, 3))

        first = self.plan([large, small], limit=1)
        second = self.plan([small, large], limit=1)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual([item["qbt_hash"] for item in first["new_items"]], ["a" * 40])
        self.assertEqual(second["new_items"], [])
        self.assertEqual(second["pending_total"], 1)

        small_item = first["new_items"][0]
        MODULE.record_detach_keep_receipt(
            self.db, small_item["item_id"],
            qbt_hashes_before=[small_item["qbt_hash"]],
            qbt_hashes_after=[], delete_files=False,
            observed_manifest_digest=small_item["manifest_sha256"],
            mount_preflight=self.preflight,
        )
        small_source = self.legacy / "Small"
        small_destination = Path(small_item["destinations"][0]["folder"])
        small_source.rename(small_destination)
        MODULE.record_organization_receipt(
            self.db, small_item["item_id"], mount_preflight=self.preflight,
        )

        resumed = self.plan([large, small], limit=1)
        self.assertEqual([item["qbt_hash"] for item in resumed["new_items"]], ["b" * 40])
        stable = self.plan([large, small], limit=1)
        self.assertEqual(stable["new_items"], [])
        self.assertEqual(stable["run_id"], first["run_id"])
        stored = MODULE.load_items(self.db)
        self.assertEqual({item["qbt_hash"] for item in stored}, {"a" * 40, "b" * 40})
        self.assertEqual(len({item["item_id"] for item in stored}), 2)

    def test_active_transfer_is_preserved_and_not_queued(self) -> None:
        active = self.torrent(
            name="Active transfer", digest="c" * 40,
            folder=self.legacy / "Active transfer", progress=0.0144,
            amount_left=98,
        )
        before = {path: path.read_bytes() for path in (self.legacy / "Active transfer").iterdir()}

        result = self.plan([active])

        self.assertEqual(result["active_preserved"], 1)
        self.assertEqual(result["new_items"], [])
        self.assertEqual(MODULE.load_items(self.db), [])
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_legacy_and_canonical_sources_target_only_canonical_root(self) -> None:
        legacy = self.torrent(name="1+2=Paradise", digest="d" * 40,
                              folder=self.legacy / "1+2=Paradise")
        canonical = self.torrent(name="Already Here", digest="e" * 40,
                                 folder=self.canonical / "Already Here [2Ew0]")

        result = self.plan([legacy, canonical])
        by_hash = {item["qbt_hash"]: item for item in result["new_items"]}
        legacy_item = by_hash["d" * 40]
        canonical_item = by_hash["e" * 40]
        self.assertEqual(legacy_item["operation"], "detach_keep_then_organize")
        self.assertEqual(
            legacy_item["destinations"][0]["folder"],
            str(self.canonical / "1+2=Paradise [2Ew0]"),
        )
        self.assertEqual(canonical_item["destinations"][0]["folder"],
                         str(self.canonical / "Already Here [2Ew0]"))
        self.assertTrue(all(
            Path(destination["folder"]).is_relative_to(self.canonical)
            for item in result["new_items"] for destination in item["destinations"]
        ))
        self.assertTrue(any(write for _, write in self.preflight_calls))
        verification = MODULE.verify_run(
            self.db, result["run_id"], mount_preflight=self.preflight,
        )
        self.assertEqual(verification["ready"], 2)

    def test_collection_root_groups_directories_and_counts_only_mkv(self) -> None:
        collection_root = self.legacy
        title = "1+2=Paradise"
        first = collection_root / title / "Episode=1.mkv"
        second = collection_root / title / "Episode=2.mkv"
        note = collection_root / title / "info.nfo"
        first.parent.mkdir(parents=True)
        first.write_bytes(b"a" * 3)
        second.write_bytes(b"b" * 4)
        note.write_bytes(b"nfo")
        torrent = {
            "hash": "9" * 40,
            "name": "HCollection umbrella",
            "state": "stalledUP",
            "progress": 1.0,
            "amount_left": 0,
            "category": "HCollection",
            "tags": "",
            "tracker": "https://nyaa.si/announce",
            "save_path": str(collection_root),
            "content_path": str(collection_root),
            "files": [
                {"name": f"{title}/Episode=1.mkv", "size": 3, "priority": 1},
                {"name": f"{title}/Episode=2.mkv", "size": 4, "priority": 1},
                {"name": f"{title}/info.nfo", "size": 3, "priority": 1},
            ],
        }

        result = self.plan([torrent])

        item = result["new_items"][0]
        layout = item["destinations"][0]
        self.assertEqual(layout["mkv_count"], 2)
        self.assertEqual(layout["folder"], str(self.canonical / "1+2=Paradise [2Ew0]"))
        self.assertEqual(len(layout["members"]), 3)

    def test_flat_single_file_at_collection_root_gets_a_title_folder(self) -> None:
        source = self.legacy / "1+2=Paradise - 01.mkv"
        source.write_bytes(b"a" * 5)
        torrent = {
            "hash": "8" * 40,
            "name": source.name,
            "state": "stalledUP",
            "progress": 1.0,
            "amount_left": 0,
            "category": "HCollection",
            "tags": "",
            "tracker": "https://sukebei.nyaa.si/announce",
            "save_path": str(self.legacy),
            "content_path": str(source),
            "files": [{"name": source.name, "size": 5, "priority": 1}],
        }

        item = self.plan([torrent])["new_items"][0]

        self.assertEqual(item["status"], "ready")
        self.assertEqual(item["destinations"][0]["folder"],
                         str(self.canonical / "1+2=Paradise [1Ew0]"))
        self.assertEqual(item["destinations"][0]["members"][0]["destination"],
                         str(self.canonical / "1+2=Paradise [1Ew0]" / source.name))

    def test_flat_episodes_of_same_title_share_counted_destination(self) -> None:
        torrents = []
        for episode, digest in ((1, "6" * 40), (2, "7" * 40)):
            name = f"1+2=Paradise - {episode:02d}.mkv"
            source = self.legacy / name
            source.write_bytes(bytes([episode]) * 5)
            torrents.append({
                "hash": digest,
                "name": name,
                "state": "stalledUP",
                "progress": 1.0,
                "amount_left": 0,
                "category": "HCollection",
                "tags": "",
                "tracker": "https://sukebei.nyaa.si/announce",
                "save_path": str(self.legacy),
                "content_path": str(source),
                "files": [{"name": name, "size": 5, "priority": 1}],
            })

        items = self.plan(torrents)["new_items"]

        self.assertEqual(len(items), 2)
        folders = {item["destinations"][0]["folder"] for item in items}
        self.assertEqual(folders, {str(self.canonical / "1+2=Paradise [2Ew0]")})

    def test_hnime_folder_uses_episode_numbers_not_file_count(self) -> None:
        torrent = self.torrent_with_filenames(
            name="Shoujo Ramune",
            digest="a" * 40,
            folder=self.legacy / "Shoujo Ramune [4Ew0]",
            filenames=("Shoujo Ramune - 07.mkv", "Shoujo Ramune - 08.mkv"),
        )

        item = self.plan([torrent])["new_items"][0]

        self.assertEqual(
            item["destinations"][0]["folder"],
            str(self.canonical / "Shoujo Ramune [7-8Ew0]"),
        )

    def test_hnime_single_uncensored_episode_keeps_number_and_marker(self) -> None:
        title = "Secret Mission - Undercover Agents Never Back Down!"
        torrent = self.torrent_with_filenames(
            name=title,
            digest="b" * 40,
            folder=self.legacy / f"{title} [1Ew0]",
            filenames=(f"{title} - 08 [UNCENSORED].mkv",),
        )

        item = self.plan([torrent])["new_items"][0]

        self.assertEqual(
            item["destinations"][0]["folder"],
            str(self.canonical / f"{title} [8-8Ew0]=unc"),
        )

    def test_hnime_folder_title_strips_release_group_batch_and_quality(self) -> None:
        torrent = self.torrent_with_filenames(
            name="[Emotion] Otonari no Nie - 01-02 (DVD 720x480 h264 AC3)",
            digest="d" * 40,
            folder=self.legacy / "[Emotion] Otonari no Nie - 01-02 (DVD 720x480 h264 AC3) [2Ew0]",
            filenames=(
                "[Emotion] Otonari no Nie - 01 (DVD 720x480 h264 AC3) [EFE6E7F1].mkv",
                "[Emotion] Otonari no Nie - 02 (DVD 720x480 h264 AC3) [A85AD332].mkv",
            ),
        )

        item = self.plan([torrent])["new_items"][0]

        self.assertEqual(
            item["destinations"][0]["folder"],
            str(self.canonical / "Otonari no Nie [2Ew0]"),
        )

    def test_generic_qbt_title_uses_specific_filename_and_unique_episode_range(self) -> None:
        doomdos = self.torrent_with_filenames(
            name="Harem",
            digest="e" * 40,
            folder=self.legacy,
            filenames=tuple(
                f"[Doomdos] - Harem Camp! - {episode:02d} [Uncensored] [Dub] [1080p OV WEB-DL].mkv"
                for episode in range(1, 9)
            ),
        )
        toonshub = self.torrent_with_filenames(
            name="Harem Camp",
            digest="f" * 40,
            folder=self.canonical,
            filenames=tuple(
                f"Harem.Camp.S01E{episode:02d}.UNCENSORED.OV.WEB-DL.ENG-ToonsHub.mkv"
                for episode in (1, 5, 7)
            ),
        )

        source = self.legacy / doomdos["files"][0]["name"]
        self.assertEqual(
            MODULE._group_title(doomdos, source, self.legacy)[0],
            "Harem Camp",
            (source.name, MODULE.display_title(source.stem), MODULE._member_title(source.name)),
        )
        source = self.canonical / toonshub["files"][0]["name"]
        self.assertEqual(
            MODULE._group_title(toonshub, source, self.canonical)[0],
            "Harem Camp",
            (source.name, MODULE._member_title(source.name)),
        )

        items = self.plan([doomdos, toonshub])["new_items"]

        self.assertEqual(len(items), 2)
        self.assertEqual(
            {item["destinations"][0]["folder"] for item in items},
            {str(self.canonical / "Harem Camp [8Ew0]=unc")},
            items,
        )

    def test_episode_number_after_numbered_title_is_selected(self) -> None:
        torrent = self.torrent_with_filenames(
            name="The 100 Girlfriends Who Really, Really, Really, Really, Really Love You",
            digest="c" * 40,
            folder=self.legacy / "The 100 Girlfriends",
            filenames=("The 100 Girlfriends - 08.mkv",),
        )

        item = self.plan([torrent])["new_items"][0]

        self.assertEqual(
            item["destinations"][0]["folder"],
            str(self.canonical / "The 100 Girlfriends [8-8Ew0]"),
        )

    def test_partial_episode_number_parsing_is_held(self) -> None:
        torrent = self.torrent_with_filenames(
            name="Numbering Needs Review",
            digest="d" * 40,
            folder=self.legacy / "Numbering Needs Review",
            filenames=("Numbering Needs Review - 07.mkv", "Unnumbered extra.mkv"),
        )

        item = self.plan([torrent])["new_items"][0]

        self.assertEqual(item["status"], "held")
        self.assertIn("episode number for every MKV", item["reason"])


    def test_destination_file_collision_holds_without_overwrite(self) -> None:
        source = self.legacy / "Collision"
        torrent = self.torrent(name="Collision", digest="f" * 40, folder=source,
                               sizes=(5,))
        target = self.canonical / "Collision [1Ew0]"
        target.mkdir()
        (target / "Episode=1.mkv").write_bytes(b"other")

        result = self.plan([torrent])

        item = result["new_items"][0]
        self.assertEqual(item["status"], "held")
        self.assertIn("collision", item["reason"])
        self.assertEqual((target / "Episode=1.mkv").read_bytes(), b"other")
        self.assertEqual((source / "Episode=1.mkv").stat().st_size, 5)

    def test_detach_receipt_requires_files_kept_and_verifies_exact_manifest(self) -> None:
        folder = self.canonical / "Keep files [2Ew0]"
        torrent = self.torrent(name="Keep files", digest="1" * 40, folder=folder)
        planned = self.plan([torrent])["new_items"][0]

        request = MODULE.worker_request(
            self.db, planned["item_id"], mount_preflight=self.preflight,
        )
        self.assertEqual(request["stage"], "qbt_detach_keep_files")
        self.assertEqual(
            request["qbt_request"]["parameters"],
            {"hashes": planned["qbt_hash"], "deleteFiles": "false"},
        )

        detached = MODULE.record_detach_keep_receipt(
            self.db,
            planned["item_id"],
            qbt_hashes_before=[planned["qbt_hash"]],
            qbt_hashes_after=[],
            delete_files=False,
            observed_manifest_digest=planned["manifest_sha256"],
            mount_preflight=self.preflight,
        )

        self.assertEqual(detached["status"], "detached_keep_verified")
        self.assertTrue(all(Path(member["source"]).is_file()
                            for member in planned["destinations"][0]["members"]))
        with self.assertRaisesRegex(ValueError, "delete_files must be false"):
            MODULE.record_detach_keep_receipt(
                self.db,
                planned["item_id"],
                qbt_hashes_before=[planned["qbt_hash"]],
                qbt_hashes_after=[],
                delete_files=True,
                observed_manifest_digest=planned["manifest_sha256"],
                mount_preflight=self.preflight,
            )

    def test_organization_receipt_finishes_only_after_exact_fixture_move(self) -> None:
        source = self.legacy / "Move Me"
        torrent = self.torrent(name="Move Me", digest="4" * 40, folder=source)
        planned = self.plan([torrent])["new_items"][0]
        MODULE.record_detach_keep_receipt(
            self.db,
            planned["item_id"],
            qbt_hashes_before=[planned["qbt_hash"]],
            qbt_hashes_after=[],
            delete_files=False,
            observed_manifest_digest=planned["manifest_sha256"],
            mount_preflight=self.preflight,
        )
        destination = Path(planned["destinations"][0]["folder"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.rename(destination)

        completed = MODULE.record_organization_receipt(
            self.db, planned["item_id"], mount_preflight=self.preflight,
        )

        self.assertEqual(completed["status"], "verified_complete")
        self.assertFalse(source.exists())
        self.assertTrue(destination.is_dir())

    def test_regular_worker_orders_organize_then_qbt_remove_keep_files(self) -> None:
        source = self.legacy / "Regular release"
        torrent = self.torrent(
            name="Regular release", digest="6" * 40, folder=source,
            tracker="https://tracker.example/announce",
        )
        planned = self.plan([torrent])["new_items"][0]
        self.assertEqual(planned["operation"], "organize_then_qbt_remove_keep")
        first_request = MODULE.worker_request(
            self.db, planned["item_id"], mount_preflight=self.preflight,
        )
        self.assertEqual(first_request["stage"], "organize_exact_manifest")
        destination = Path(planned["destinations"][0]["folder"])
        source.rename(destination)
        organized = MODULE.record_organization_receipt(
            self.db, planned["item_id"], mount_preflight=self.preflight,
        )
        self.assertEqual(organized["status"], "organized_waiting_qbt_remove")

        second_request = MODULE.worker_request(
            self.db, planned["item_id"], mount_preflight=self.preflight,
        )
        self.assertEqual(second_request["stage"], "qbt_remove_keep_files")
        self.assertEqual(
            second_request["qbt_request"]["parameters"],
            {"hashes": planned["qbt_hash"], "deleteFiles": "false"},
        )
        completed = MODULE.record_qbt_remove_receipt(
            self.db, planned["item_id"],
            qbt_hashes_before=[planned["qbt_hash"]], qbt_hashes_after=[],
            delete_files=False,
            observed_manifest_digest=planned["manifest_sha256"],
            mount_preflight=self.preflight,
        )
        self.assertEqual(completed["status"], "verified_complete")
        self.assertTrue(destination.is_dir())

    def test_source_mount_failure_holds_without_touching_files(self) -> None:
        folder = self.legacy / "Offline source"
        torrent = self.torrent(name="Offline source", digest="5" * 40, folder=folder)
        original = {path.name: path.read_bytes() for path in folder.iterdir()}

        def preflight(paths, write=False):
            values = tuple(str(path) for path in paths)
            self.preflight_calls.append((values, write))
            if any(str(self.legacy) in value for value in values):
                raise RuntimeError("legacy mount unavailable")
            return []

        result = MODULE.plan_snapshot(
            self.db, self.snapshot([torrent]), batch_limit=5,
            canonical_root=self.canonical, legacy_roots=[self.legacy],
            mount_preflight=preflight,
        )

        self.assertEqual(result["new_items"][0]["status"], "held")
        self.assertIn("legacy mount unavailable", result["new_items"][0]["reason"])
        self.assertEqual(original, {path.name: path.read_bytes() for path in folder.iterdir()})
        old_manifest_digest = MODULE.load_items(self.db)[0]["manifest_sha256"]
        current_manifest_digest = MODULE._sha256(MODULE._json_bytes(MODULE._row_files(torrent)))
        self.assertEqual(old_manifest_digest, current_manifest_digest)
        connection = MODULE._connect(self.db)
        try:
            stored_manifest_digest = connection.execute(
                "SELECT manifest_sha256 FROM hnime_queue_items WHERE qbt_hash=?",
                (torrent["hash"],),
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(stored_manifest_digest, current_manifest_digest)

        retried = MODULE.plan_snapshot(
            self.db, self.snapshot([torrent]), batch_limit=5,
            canonical_root=self.canonical, legacy_roots=[self.legacy],
            mount_preflight=self.preflight, retry_held=True,
        )
        self.assertEqual(len(retried["new_items"]), 1, msg=str(retried))
        self.assertEqual(retried["new_items"][0]["status"], "ready")
        self.assertEqual(retried["pending_total"], 1)

    def test_non_sukebei_completed_and_bad_root_are_not_applied(self) -> None:
        regular = self.torrent(name="regular", digest="2" * 40,
                               folder=self.legacy / "regular",
                               tracker="https://nyaa.si/announce")
        outside = self.torrent(name="outside", digest="3" * 40,
                               folder=self.root / "outside")
        result = self.plan([regular, outside])
        self.assertEqual(len(result["new_items"]), 2)
        by_hash = {item["qbt_hash"]: item for item in result["new_items"]}
        self.assertEqual(by_hash["2" * 40]["status"], "ready")
        self.assertEqual(by_hash["2" * 40]["operation"], "organize_then_qbt_remove_keep")
        self.assertEqual(by_hash["3" * 40]["status"], "held")
        self.assertIn("outside canonical and legacy", by_hash["3" * 40]["reason"])
        self.assertEqual(result["included_non_sukebei"], 1)
        self.assertEqual(result["held_outside_roots"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""Offline regressions for the qBittorrent search/queue entry point."""

import importlib.util
import json
import tempfile
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("qbt_search_queue.py")
SPEC = importlib.util.spec_from_file_location("qbt_search_queue_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeQbt:
    def __init__(self):
        self.calls = []
        self.infos = []
        self.status_reads = 0
        self.location_response = "Ok."
        self.torrent_files = []
        self.download_limits = []
        self.add_name = "Drama 720p ENG SUB"
        self.add_hash = "d" * 40
        self.defer_delete_files = False
        self.categories = {}
        self.rss_rules = {}
        self.rss_feeds = {}

    def json(self, endpoint, values=None):
        self.calls.append(("GET", endpoint, values))
        if endpoint == "/api/v2/torrents/categories":
            return self.categories
        if endpoint == "/api/v2/rss/rules":
            return self.rss_rules
        if endpoint == "/api/v2/rss/items":
            return self.rss_feeds
        if endpoint == "/api/v2/search/plugins":
            return [{"name": "engine1", "enabled": True}, {"name": "off", "enabled": False}]
        if endpoint == "/api/v2/search/status":
            self.status_reads += 1
            return [{"id": 7, "status": "Stopped"}]
        if endpoint == "/api/v2/search/results":
            return {"results": [
                {"fileName": "Drama 1080p raw", "fileUrl": "magnet:?xt=urn:btih:1", "fileSize": 100, "nbSeeders": 5},
                {"fileName": "Drama 720p ENG SUB", "fileUrl": "magnet:?xt=urn:btih:2", "fileSize": 200, "nbSeeders": 1},
                {"fileName": "Drama 480p ENG SUB", "fileUrl": "magnet:?xt=urn:btih:3", "fileSize": 20, "nbSeeders": 0},
                {"fileName": "CRITICAL error check log file", "fileUrl": "magnet:?xt=urn:btih:4", "fileSize": 400, "nbSeeders": 100},
            ]}
        raise AssertionError(endpoint)

    def request(self, method, endpoint, values=None):
        self.calls.append((method, endpoint, values))
        if endpoint == "/api/v2/search/start":
            return json.dumps({"id": 7})
        if endpoint == "/api/v2/torrents/add":
            self.infos = [{"name": self.add_name, "hash": self.add_hash, "state": "downloading", "save_path": values["savepath"]}]
            return "Ok."
        if endpoint == "/api/v2/torrents/filePrio":
            ids = {int(value) for value in values["id"].split("|")}
            for row in self.torrent_files:
                if row["index"] in ids:
                    row["priority"] = int(values["priority"])
            return "Ok."
        if endpoint == "/api/v2/torrents/setDownloadLimit":
            self.download_limits.append((values["hashes"], int(values["limit"])))
            return "Ok."
        if endpoint == "/api/v2/torrents/resume":
            for row in self.infos:
                if row["hash"] in values["hashes"].split("|"):
                    row["state"] = "downloading"
            return "Ok."
        if endpoint == "/api/v2/torrents/delete":
            self.infos = [row for row in self.infos if row["hash"] not in values["hashes"].split("|")]
            return "Ok."
        if endpoint == "/api/v2/search/delete":
            return "Ok."
        if endpoint == "/api/v2/torrents/setLocation":
            selected = set(values["hashes"].split("|"))
            for info in self.infos:
                if info["hash"] in selected:
                    info["save_path"] = values["location"]
            return self.location_response
        if endpoint == "/api/v2/torrents/editCategory":
            category = values["category"]
            self.categories[category]["savePath"] = values["savePath"]
            return "Ok."
        raise AssertionError(endpoint)

    def info(self, torrent_hash=None):
        if torrent_hash:
            return [row for row in self.infos if row["hash"] == torrent_hash]
        return self.infos

    def files(self, torrent_hash):
        return self.torrent_files

    def delete(self, torrent_hash, delete_files):
        matching = [row for row in self.infos if row["hash"] == torrent_hash]
        self.request("POST", "/api/v2/torrents/delete", {
            "hashes": torrent_hash,
            "deleteFiles": "true" if delete_files else "false",
        })
        if delete_files and not self.defer_delete_files:
            for row in matching:
                content_path = Path(str(row.get("content_path") or ""))
                if content_path.is_file():
                    content_path.unlink()


def main():
    assert MODULE._magnet_info_hash("magnet:?xt=urn:btih:" + "a" * 40) == "a" * 40
    assert MODULE._magnet_info_hash("https://example.invalid/release.torrent") == ""
    client = FakeQbt()
    job_id, rows = MODULE.search(client, "Drama", sleep=lambda _: None)
    assert job_id == 7
    assert rows[0]["fileName"] == "Drama 720p ENG SUB"
    assert rows[1]["fileName"] == "Drama 1080p raw"
    assert rows[2]["nbSeeders"] == 0
    assert len(rows) == 3
    assert MODULE.matches_search_title("You Are My Desire S01", "You Are Desire")
    assert MODULE.matches_search_title("白日梦我 第01集", "白日梦我")
    assert not MODULE.matches_search_title("Spider-Man Brand New Day", "白日梦我")
    korean = dict(fileName="너의.그라운드.E01.1080p", fileSize=123, nbSeeders=1,
                  fileUrl="https://example.invalid/episode")
    assert MODULE.rank_results([korean], "너의 그라운드") == [korean]
    assert MODULE.matches_search_title("너의그라운드.E01", "너의 그라운드 E01")
    assert not MODULE.matches_search_title("다른 드라마.E01", "너의 그라운드 E01")
    assert not MODULE.matches_search_title("너의 그라운드.E02", "너의 그라운드 E01")
    assert client.calls[-1][1] == "/api/v2/search/delete"

    # Plugin failures can look like 1 TiB releases with 100 seeders.
    failure = {"fileName": "[Win the Mall][Error]: upstream is not response!",
               "fileSize": 1 << 40, "nbSeeders": 100, "fileUrl": "https://example.invalid/error"}
    assert not MODULE.matches_search_title(failure["fileName"], "Win the Mall")
    assert MODULE.rank_results([failure], "Win the Mall") == []
    assert MODULE.matches_search_title("Human Error S01E02", "Human Error")
    delayed = FakeQbt()
    job, partial, incomplete = MODULE.search_snapshot(delayed, "Drama", timeout=0)
    assert job == 7 and incomplete and partial == rows
    assert delayed.calls[-1][1] == "/api/v2/search/delete"
    try:
        MODULE.search_snapshot(delayed, "No matches", timeout=0)
    except TimeoutError:
        assert delayed.calls[-1][1] == "/api/v2/search/delete"
    else:
        raise AssertionError("timeout without matches must not imply a complete empty search")

    primary_root = Path("/media/kyz/sshflashtor/_hnime")
    old_root = Path("/media/kyz/sshhlashtor/_hnime")
    client.categories = {
        "HCollection": {"savePath": str(old_root)},
        "Unrelated": {"savePath": "/downloads/other"},
    }
    client.rss_rules = {
        "HCollection": {
            "enabled": True, "assignedCategory": "HCollection", "savePath": str(old_root),
            "addPaused": False, "useRegex": False,
        },
        "unrelated": {"enabled": True, "assignedCategory": "Other", "savePath": "/downloads/other"},
    }
    client.rss_feeds = {"feeds": {
        "hcollection": {"name": "HCollection", "isFolder": True, "children": {}},
        "other": {"name": "Other", "isFolder": True, "children": {}},
    }}
    client.infos = [
        {"hash": "a" * 40, "name": "Finished H", "state": "stalledUP", "progress": 1,
         "amount_left": 0, "category": "HCollection", "tags": "", "save_path": str(old_root),
         "content_path": str(old_root / "Finished H"), "size": 20},
        {"hash": "b" * 40, "name": "Tagged H", "state": "downloading", "progress": .5,
         "amount_left": 10, "category": "", "tags": "HCollection,keep", "save_path": "/downloads",
         "content_path": "/downloads/Tagged H", "size": 20},
        {"hash": "c" * 40, "name": "Unrelated", "state": "stalledUP", "progress": 1,
         "amount_left": 0, "category": "Other", "tags": "", "save_path": "/downloads/other",
         "content_path": "/downloads/other/Unrelated", "size": 20},
    ]
    client.torrent_files = [{"name": "episode.mkv", "size": 20, "priority": 1}]
    with patch.object(MODULE.sorter, "preflight_media_paths") as preflight:
        inspection = MODULE.inspect_hnime_collection(client, "HCollection", [primary_root, old_root])
    preflight.assert_called_once_with([primary_root, old_root], False)
    assert inspection["categories"] == [
        {"name": "HCollection", "save_path": str(old_root)},
        {"name": "Unrelated", "save_path": "/downloads/other"},
    ]
    assert inspection["torrent_summary"]["matched"] == 2
    assert inspection["torrent_summary"]["completed"] == 1
    assert [row["hash"] for row in inspection["matched_torrents"]] == ["a" * 40, "b" * 40]
    active = inspection["matched_torrents"][1]
    assert active["state"] == "downloading"
    assert active["save_path"] == "/downloads"
    assert active["content_path"] == "/downloads/Tagged H"
    assert [row["hash"] for row in inspection["completed_torrents"]] == ["a" * 40]
    assert inspection["completed_torrents"][0]["files"][0]["name"] == "episode.mkv"
    assert [row["name"] for row in inspection["rss_rules"]] == ["HCollection"]
    assert inspection["rss_feeds"] == [
        {"name": "HCollection", "path": ["HCollection"], "is_folder": True},
    ]

    client.categories = {"Hnime": {"savePath": ""}}
    category_path = MODULE.set_category_save_path(
        client, "Hnime", "", primary_root,
    )
    assert category_path == {
        "category": "Hnime", "changed": True, "previous": "", "save_path": str(primary_root),
    }
    category_call = next(call for call in client.calls if call[1] == "/api/v2/torrents/editCategory")
    assert category_call[2] == {"category": "Hnime", "savePath": str(primary_root)}
    assert MODULE.set_category_save_path(client, "Hnime", str(primary_root), primary_root)["changed"] is False
    try:
        MODULE.set_category_save_path(client, "Hnime", "", old_root)
    except ValueError as exc:
        assert "does not match" in str(exc)
    else:
        raise AssertionError("category path drift was not rejected")

    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "King of Painting.mkv"
        path.write_bytes(b"decoded movie")
        digest = "f" * 40
        client.infos = [{
            "hash": digest,
            "state": "stalledUP",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(path.parent),
            "content_path": str(path),
        }]
        client.torrent_files = [{
            "index": 0,
            "name": path.name,
            "size": path.stat().st_size,
            "priority": 1,
        }]
        with patch.object(MODULE.sorter, "preflight_media_paths") as preflight, patch.object(
            MODULE.sorter, "verify_media_integrity", return_value="verified",
        ):
            detached = MODULE.detach_completed_keep_files(client, digest, path, path.stat().st_size)
        assert detached["detached"] is True
        assert detached["path"] == str(path)
        assert path.is_file()
        delete_call = [call for call in client.calls if call[1] == "/api/v2/torrents/delete"][-1]
        assert delete_call[2] == {"hashes": digest, "deleteFiles": "false"}
        assert preflight.call_count == 2

        client.infos = [{
            "hash": digest,
            "state": "downloading",
            "progress": 0.5,
            "amount_left": 1,
            "save_path": str(path.parent),
            "content_path": str(path),
        }]
        with patch.object(MODULE.sorter, "preflight_media_paths"):
            try:
                MODULE.detach_completed_keep_files(client, digest, path, path.stat().st_size)
            except ValueError as exc:
                assert "incomplete" in str(exc)
            else:
                raise AssertionError("an incomplete torrent was detached")
        assert path.is_file()

    with tempfile.TemporaryDirectory() as temp:
        MODULE.STATE_DIR = Path(temp)
        MODULE.save_search_plan(job_id, "Drama", rows)
        destination = MODULE.sorter.EASTERN_STAGING / "You Are Desire S01"
        result = MODULE.queue_result(client, job_id, 0, destination)
        assert result["added"]
        add_call = next(call for call in client.calls if call[1] == "/api/v2/torrents/add")
        assert add_call[2]["savepath"] == str(destination)
        assert add_call[2]["paused"] == "false"
        try:
            MODULE.queue_result(client, job_id, 2, destination)
        except ValueError as exc:
            assert "zero seeders" in str(exc)
        else:
            raise AssertionError("zero-seeder result was queued")

        selected_plan = [{
            "fileName": "Ladies versus Butlers! Season 1 + Specials + Extras UNCEN BD Dual Audio",
            "fileUrl": "magnet:?xt=urn:btih:" + "a" * 40,
            "fileSize": 7_309_949_841,
            "nbSeeders": 3,
        }]
        MODULE.save_search_plan(job_id + 1, "Ladies versus Butlers Specials", selected_plan)
        client.infos = []
        client.add_name = selected_plan[0]["fileName"]
        client.add_hash = "a" * 40
        client.torrent_files = [
            {"index": 0, "name": "Release/Episode 01.mkv", "size": 900, "priority": 1},
            {"index": 1, "name": "Release/Episode 12.mkv", "size": 900, "priority": 1},
            *[
                {"index": index, "name": f"Release/Extras/Special {index - 1:02}.mkv", "size": 100, "priority": 1}
                for index in range(2, 8)
            ],
            {"index": 8, "name": "Release/Extras/NCOP.mkv", "size": 50, "priority": 1},
        ]
        selected = MODULE.queue_result_selected(
            client, job_id + 1, 0, destination, "special", 6,
            timeout=1, sleep=lambda _: None,
        )
        assert selected["selected_count"] == 6
        assert selected["excluded_count"] == 3
        assert all(row["priority"] == 0 for row in client.torrent_files if row["index"] in {0, 1, 8})
        assert all(row["priority"] == 1 for row in client.torrent_files if row["index"] in set(range(2, 8)))
        selected_add = [call for call in client.calls if call[1] == "/api/v2/torrents/add"][-1]
        assert selected_add[2]["paused"] == "false"
        file_priority = [call for call in client.calls if call[1] == "/api/v2/torrents/filePrio"][-1]
        assert file_priority[2] == {"hash": "a" * 40, "id": "0|1|8", "priority": "0"}
        assert client.download_limits == [("a" * 40, 0)], client.download_limits
        assert client.infos[0]["state"] == "downloading"

        client.add_hash = "b" * 40
        client.infos = []
        client.torrent_files = [
            {"index": index, "name": f"Release/Episode {index + 1:02}.mkv", "size": 900, "priority": 1}
            for index in range(9)
        ]
        range_plan = [{**selected_plan[0], "fileUrl": "magnet:?xt=urn:btih:" + "b" * 40}]
        MODULE.save_search_plan(job_id + 3, "Ladies versus Butlers Specials", range_plan)
        selected_range = MODULE.queue_result_selected(
            client, job_id + 3, 0, destination,
            "Episode 04|Episode 05|Episode 06|Episode 07|Episode 08|Episode 09", 6,
            timeout=1, sleep=lambda _: None,
        )
        assert selected_range["selected_count"] == 6
        assert selected_range["excluded_count"] == 3
        range_priority = [call for call in client.calls if call[1] == "/api/v2/torrents/filePrio"][-1]
        assert range_priority[2] == {"hash": "b" * 40, "id": "0|1|2", "priority": "0"}

        client.add_hash = "a" * 40
        direct_plan = [{**selected_plan[0], "fileUrl": "https://example.invalid/release.torrent"}]
        MODULE.save_search_plan(job_id + 2, "Ladies versus Butlers Specials", direct_plan)
        calls_before = len(client.calls)
        try:
            MODULE.queue_result_selected(
                client, job_id + 2, 0, destination, "special", 6,
                timeout=1, sleep=lambda _: None,
            )
        except ValueError as exc:
            assert "known torrent infohash" in str(exc)
        else:
            raise AssertionError("selected-file queue accepted a release with no cleanup hash")
        assert len(client.calls) == calls_before

        client.infos = [{
            "hash": "a" * 40,
            "name": "Unrelated display alias",
            "state": "downloading",
            "save_path": str(destination),
        }]
        calls_before = len(client.calls)
        try:
            MODULE.queue_result_selected(
                client, job_id + 1, 0, destination, "special", 6,
                timeout=1, sleep=lambda _: None,
            )
        except ValueError as exc:
            assert "infohash is already present" in str(exc)
        else:
            raise AssertionError("an existing magnet hash was accepted")
        assert len(client.calls) == calls_before

        client.infos = []
        client.torrent_files = [
            {"index": index, "name": f"Release/Special {index:02}.mkv", "size": 100, "priority": 1}
            for index in range(5)
        ]
        try:
            MODULE.queue_result_selected(
                client, job_id + 1, 0, destination, "special", 6,
                timeout=1, sleep=lambda _: None,
            )
        except ValueError as exc:
            assert "expected exactly 6" in str(exc)
        else:
            raise AssertionError("ambiguous selected-file set was queued")
        delete_call = [call for call in client.calls if call[1] == "/api/v2/torrents/delete"][-1]
        assert delete_call[2] == {"hashes": "a" * 40, "deleteFiles": "true"}
        assert client.infos == []

    release_client = FakeQbt()
    release_client.infos = [{
        "hash": "b" * 40,
        "name": "Zoku season pack",
        "state": "metaDL",
        "save_path": "/media/kyz/sshflashtor/_as-new/Zoku",
    }]
    released = MODULE.release_metadata_limit(release_client, "b" * 40)
    assert released["state"] == "metaDL"
    assert release_client.download_limits == [("b" * 40, 0)]
    try:
        MODULE.release_metadata_limit(release_client, "not-an-exact-hash")
    except ValueError as exc:
        assert "exact 40-character" in str(exc)
    else:
        raise AssertionError("metadata limit reset accepted a non-exact hash")

    source = MODULE.sorter.EASTERN_STAGING / "wrong-title"
    destination = MODULE.sorter.EASTERN_STAGING / "canonical-title"
    client.infos = [
        {"hash": "a" * 40, "name": "Episode 01", "state": "downloading", "save_path": str(source)},
        {"hash": "b" * 40, "name": "Episode 02", "state": "metaDL", "save_path": str(source)},
    ]
    result = MODULE.move_selected(client, ["a" * 40, "b" * 40], source, destination)
    assert result["moved"] == 2
    assert all(info["save_path"] == str(destination) for info in client.infos)
    location_call = next(call for call in client.calls if call[1] == "/api/v2/torrents/setLocation")
    assert location_call[2] == {"hashes": "|".join(["a" * 40, "b" * 40]), "location": str(destination)}
    client.location_response = "Fails."
    client.infos = [
        {"hash": "c" * 40, "name": "Episode 03", "state": "downloading", "save_path": str(source)},
    ]
    result = MODULE.move_selected(client, ["c" * 40], source, destination)
    assert result["moved"] == 1
    assert result["qbt_response"] == "Fails."

    client.infos[0]["save_path"] = str(destination)
    calls_before = len(client.calls)
    try:
        MODULE.move_selected(client, ["c" * 40], source, destination)
    except ValueError as exc:
        assert "current save path" in str(exc)
    else:
        raise AssertionError("changed qB save path was moved")
    assert len(client.calls) == calls_before

    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp) / "Tank Chair S01"
        folder.mkdir()
        duplicate = folder / "replacement.mkv"
        keeper = folder / "english-keeper.mkv"
        duplicate.write_bytes(b"verified replacement")
        keeper.write_bytes(b"smaller English-subtitled keeper")
        digest = "c" * 40
        client.infos = [{
            "hash": digest,
            "name": duplicate.name,
            "state": "stalledUP",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(folder),
            "content_path": str(duplicate),
        }]
        client.torrent_files = [{
            "index": 0,
            "name": duplicate.name,
            "size": duplicate.stat().st_size,
            "priority": 1,
        }]
        client.defer_delete_files = True
        calls_before = len(client.calls)
        try:
            MODULE.remove_verified_duplicate(
                client, digest, duplicate, duplicate.stat().st_size,
                keeper, keeper.stat().st_size, english_confirmation="pending",
                sleep=lambda _: None,
            )
        except ValueError as exc:
            assert "English-subtitle confirmation" in str(exc)
        else:
            raise AssertionError("duplicate removal accepted an unverified English keeper")
        assert len(client.calls) == calls_before
        assert duplicate.is_file() and keeper.is_file()
        original_verify = MODULE.sorter.verify_media_integrity
        MODULE.sorter.verify_media_integrity = lambda path: "verified" if Path(path).is_file() else None

        def finish_async_delete(_delay):
            if duplicate.is_file():
                duplicate.unlink()

        try:
            removed = MODULE.remove_verified_duplicate(
                client, digest, duplicate, duplicate.stat().st_size,
                keeper, keeper.stat().st_size, english_confirmation="confirmed",
                sleep=finish_async_delete,
            )
        finally:
            MODULE.sorter.verify_media_integrity = original_verify
        assert removed["deleted"] is True
        assert removed["deleted_bytes"] == len(b"verified replacement")
        assert removed["keeper_bytes"] == len(b"smaller English-subtitled keeper")
        assert not duplicate.exists() and keeper.is_file()
        assert client.infos == []
        delete_call = [call for call in client.calls if call[1] == "/api/v2/torrents/delete"][-1]
        assert delete_call[2] == {"hashes": digest, "deleteFiles": "true"}

    metadata_hash = "c" * 40
    metadata_name = "All New Traffic Cops S13E25 1080p HDTV H264-DARKFLiX"
    metadata_path = "/media/kyz/sshhlashtor/_ws2sort/All New Traffic Cops S13"
    client.infos = [{
        "hash": metadata_hash,
        "name": metadata_name,
        "state": "metaDL",
        "progress": 0,
        "save_path": metadata_path,
        "content_path": "",
        "size": 0,
    }]
    client.torrent_files = []
    removed = MODULE.remove_empty_metadata_torrent(
        client, metadata_hash, metadata_name, metadata_path,
    )
    assert removed["removed"] is True and removed["hash"] == metadata_hash
    assert client.infos == []
    delete_call = [call for call in client.calls if call[1] == "/api/v2/torrents/delete"][-1]
    assert delete_call[2] == {"hashes": metadata_hash, "deleteFiles": "false"}

    client.infos = [{
        "hash": metadata_hash,
        "name": metadata_name,
        "state": "metaDL",
        "progress": 0,
        "save_path": metadata_path,
        "content_path": "",
        "size": 0,
    }]
    client.torrent_files = [{"index": 0, "name": "unexpected.mkv", "size": 1, "priority": 1}]
    calls_before = len(client.calls)
    try:
        MODULE.remove_empty_metadata_torrent(
            client, metadata_hash, metadata_name, metadata_path,
        )
    except ValueError as exc:
        assert "file manifest is not empty" in str(exc)
    else:
        raise AssertionError("metadata cleanup accepted a torrent with files")
    assert len(client.calls) == calls_before
    assert client.infos and client.infos[0]["hash"] == metadata_hash

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        downloads = root / "Downloads"
        library = root / "Jurassic Park and World Collection"
        downloads.mkdir()
        library.mkdir()
        duplicate = downloads / "Jurassic.World.2015.TRUEFRENCH.avi"
        keeper = library / "Jurassic World (2015) KartiKing.mkv"
        duplicate.write_bytes(b"larger foreign-language duplicate")
        keeper.write_bytes(b"smaller playable keeper")
        digest = "e" * 40
        client.infos = [{
            "hash": digest,
            "name": "Jurassic.World.2015.TRUEFRENCH",
            "state": "stalledUP",
            "progress": 1,
            "amount_left": 0,
            "save_path": str(downloads),
            "content_path": str(duplicate),
        }]
        client.torrent_files = [{
            "index": 0,
            "name": duplicate.name,
            "size": duplicate.stat().st_size,
            "priority": 1,
        }]
        client.defer_delete_files = False
        original_verify = MODULE.sorter.verify_media_integrity
        MODULE.sorter.verify_media_integrity = lambda path: "verified" if Path(path).is_file() else None
        try:
            try:
                MODULE.remove_verified_duplicate(
                    client, digest, duplicate, duplicate.stat().st_size,
                    keeper, keeper.stat().st_size, english_confirmation="",
                    canonical_identity="Jurassic Park 1993",
                )
            except ValueError as exc:
                assert "canonical title/year" in str(exc)
            else:
                raise AssertionError("cross-folder duplicate accepted a mismatched title identity")
            assert duplicate.is_file() and keeper.is_file()
            removed = MODULE.remove_verified_duplicate(
                client, digest, duplicate, duplicate.stat().st_size,
                keeper, keeper.stat().st_size, english_confirmation="",
                canonical_identity="Jurassic World 2015",
            )
        finally:
            MODULE.sorter.verify_media_integrity = original_verify
        assert removed["deleted"] is True
        assert removed["deleted_bytes"] == len(b"larger foreign-language duplicate")
        assert removed["keeper_bytes"] == len(b"smaller playable keeper")
        assert not duplicate.exists() and keeper.is_file()
        assert client.infos == []
        delete_call = [call for call in client.calls if call[1] == "/api/v2/torrents/delete"][-1]
        assert delete_call[2] == {"hashes": digest, "deleteFiles": "true"}


if __name__ == "__main__":
    main()

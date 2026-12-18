#!/usr/bin/env python3
"""Offline regressions for the qBittorrent search/queue entry point."""

import importlib.util
import json
import tempfile
from pathlib import Path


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

    def json(self, endpoint, values=None):
        self.calls.append(("GET", endpoint, values))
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
            self.infos = [{"name": "Drama 720p ENG SUB", "hash": "new", "state": "downloading", "save_path": values["savepath"]}]
            return "Ok."
        if endpoint == "/api/v2/search/delete":
            return "Ok."
        raise AssertionError(endpoint)

    def info(self):
        return self.infos


def main():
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
    assert client.calls[-1][1] == "/api/v2/search/delete"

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


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Regression checks for lowering qB priority of torrents stored under _hgame."""

import importlib.util
from pathlib import Path
import sys


SCRIPT = Path(__file__).with_name("manage_hgame_priority.py")
SPEC = importlib.util.spec_from_file_location("manage_hgame_priority_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def torrent(
    torrent_hash: str,
    *,
    save_path: str = "/media/library/_hgame",
    content_path: str = "/media/library/_hgame/Game/game.mkv",
    state: str = "downloading",
    force_start: bool = False,
) -> dict[str, object]:
    return {
        "hash": torrent_hash,
        "name": "Sample title",
        "save_path": save_path,
        "content_path": content_path,
        "state": state,
        "force_start": force_start,
        "priority": 0,
    }


def main() -> None:
    assert MODULE.path_stored_in_hgame("/media/library/_hgame/Game")
    assert MODULE.path_stored_in_hgame("/media/library/_hgame")
    assert not MODULE.path_stored_in_hgame("/media/library/_hgame-backup/Game")
    assert not MODULE.path_stored_in_hgame("/media/library/Other/_hgame-copy")

    matched = MODULE.matching_torrents([
        torrent("a", state="pausedDL"),
        torrent("b", save_path="/media/library/Other", content_path="/media/library/_hgame/Game/file.mkv"),
        torrent("c", save_path="/media/library/Other", content_path="/media/library/Other/_hgame-copy/file.mkv"),
        torrent("d", save_path="/media/library/_hgame", force_start=True),
    ])
    assert [row["hash"] for row in matched] == ["a", "b", "d"]
    plan = MODULE.make_plan(matched, created_at="fixed-time")
    assert plan["created_at"] == "fixed-time"
    assert [row["hash"] for row in plan["items"]] == ["a", "b", "d"]

    class FakeQbt:
        def __init__(self, rows: list[dict[str, object]]) -> None:
            self.rows = rows
            self.calls: list[tuple[str, dict[str, object]]] = []

        def info(self, _torrent_hash: str | None = None) -> list[dict[str, object]]:
            return self.rows

        def request(
            self, method: str, endpoint: str, values: dict[str, object] | None = None
        ) -> str:
            self.calls.append((endpoint, values or {}))
            return "Ok."

    paused_before = torrent("a", state="pausedDL")
    paused_before["priority"] = 3
    active_before = torrent(
        "b", save_path="/media/library/Other",
        content_path="/media/library/_hgame/Game/file.mkv",
    )
    active_before["priority"] = 4
    forced_before = torrent("d", save_path="/media/library/_hgame", force_start=True)
    forced_before["priority"] = 5
    unrelated = torrent(
        "other", save_path="/media/library/Other",
        content_path="/media/library/Other/title.mkv",
    )
    unrelated["priority"] = 2
    assert MODULE._same_storage_path(plan["items"][1], active_before)
    fake = FakeQbt([paused_before, active_before, forced_before, unrelated])
    applied = MODULE.apply_plan(fake, plan)
    assert applied["applied_hashes"] == ["a", "b", "d"], applied
    assert fake.calls == [(
        "/api/v2/torrents/bottomPrio", {"hashes": "a|b|d"}
    )]
    assert paused_before["state"] == "pausedDL"
    assert paused_before["force_start"] is False
    assert forced_before["force_start"] is True
    assert "filePrio" not in repr(fake.calls)

    verified = MODULE.verify_plan(plan, applied, fake.info())
    assert verified["verified_hashes"] == ["a", "b", "d"]
    assert verified["failures"] == []
    assert verified["at_bottom"] is True

    stale_fake = FakeQbt([torrent(
        "a", save_path="/media/library/Other", content_path="/media/library/Other/file.mkv",
        state="pausedDL",
    )])
    stale_result = MODULE.apply_plan(stale_fake, {"items": [plan["items"][0]]})
    assert stale_result["applied_hashes"] == []
    assert stale_result["skipped"] == [{"hash": "a", "reason": "storage_path_changed"}]
    assert stale_fake.calls == []


if __name__ == "__main__":
    main()

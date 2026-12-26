#!/usr/bin/env python3
"""Offline regressions for the one-item HCollection qB apply helper."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("hnime_queue_worker.py")
SPEC = importlib.util.spec_from_file_location("hnime_queue_worker_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class FakeQbt:
    def __init__(self, row: dict, files: list[dict], events: list[tuple]):
        self.rows = [dict(row)]
        self.file_rows = [dict(item) for item in files]
        self.events = events
        self.location_calls: list[str] = []
        self.rename_calls: list[tuple[str, str]] = []
        self.delete_calls: list[tuple[str, bool]] = []
        self.rename_confirmation_delay = 0
        self.pending_rename: tuple[str, str, int] | None = None
        self.files_calls = 0
        self.files_fetches = 0
        self._files_cache: list[dict] | None = None

    def info(self, torrent_hash: str | None = None) -> list[dict]:
        if torrent_hash is None:
            return [dict(row) for row in self.rows]
        return [dict(row) for row in self.rows
                if row["hash"].lower() == torrent_hash.lower()]

    def files(self, torrent_hash: str) -> list[dict]:
        self.files_calls += 1
        if self._files_cache is not None:
            return [dict(row) for row in self._files_cache]
        self.files_fetches += 1
        if self.pending_rename is not None:
            old_path, new_path, remaining = self.pending_rename
            if remaining:
                self.pending_rename = (old_path, new_path, remaining - 1)
            else:
                for member in self.file_rows:
                    if member["name"] == old_path:
                        member["name"] = new_path
                        break
                self.pending_rename = None
        self._files_cache = [dict(row) for row in self.file_rows]
        return [dict(row) for row in self._files_cache]

    def invalidate_files(self, torrent_hash: str) -> None:
        self._files_cache = None

    def set_location(self, torrent_hash: str, location: Path) -> None:
        self.events.append(("qbt", "set_location", str(location)))
        row = self._row(torrent_hash)
        old_root = Path(row["save_path"])
        for member in self.file_rows:
            old = old_root / member["name"]
            new = location / member["name"]
            if old != new:
                new.parent.mkdir(parents=True, exist_ok=True)
                old.rename(new)
        row["save_path"] = str(location)
        self.location_calls.append(str(location))

    def rename_file(self, torrent_hash: str, old_path: str, new_path: str) -> None:
        self.events.append(("qbt", "rename_file", old_path, new_path))
        row = self._row(torrent_hash)
        root = Path(row["save_path"])
        old = root / old_path
        new = root / new_path
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)
        if not any(member["name"] == old_path for member in self.file_rows):
            raise AssertionError(f"no qB member named {old_path}")
        self.pending_rename = (old_path, new_path, self.rename_confirmation_delay)
        self.invalidate_files(torrent_hash)
        self.rename_calls.append((old_path, new_path))

    def delete(self, torrent_hash: str, delete_files: bool) -> None:
        self.events.append(("qbt", "delete", delete_files))
        self.delete_calls.append((torrent_hash, delete_files))
        self.rows = [row for row in self.rows if row["hash"] != torrent_hash]

    def _row(self, torrent_hash: str) -> dict:
        matches = [row for row in self.rows if row["hash"] == torrent_hash]
        if len(matches) != 1:
            raise AssertionError("expected one exact fake qB record")
        return matches[0]


class HnimeQueueWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.canonical = self.base / "sshflashtor" / "_hnime"
        self.legacy = self.base / "sshhlashtor" / "_hnime"
        self.canonical.mkdir(parents=True)
        self.legacy.mkdir(parents=True)
        self.name = "Original Title/episode 01.mkv"
        self.source = self.legacy / self.name
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"verified fixture bytes")
        self.destination = self.canonical / "Canonical Title [1Ew0]" / "episode 01.mkv"
        self.digest = "a" * 40
        self.manifest = [{"name": self.name, "size": self.source.stat().st_size,
                          "priority": 1}]
        self.events: list[tuple] = []
        self.preflight_calls: list[tuple[tuple[str, ...], bool]] = []

        def preflight(paths, write=False):
            values = tuple(str(Path(path)) for path in paths)
            if not values:
                raise AssertionError("mount preflight received no paths")
            if any(not Path(path).is_relative_to(self.base) for path in values):
                raise AssertionError(f"unexpected non-fixture path in preflight: {values}")
            self.preflight_calls.append((values, write))
            self.events.append(("preflight", write))

        self.preflight = preflight
        self.payload = {
            "qbt_hash": self.digest,
            "source_path": str(self.legacy),
            "save_path": str(self.legacy),
            "canonical_root": str(self.canonical),
            "manifest": self.manifest,
            "manifest_sha256": MODULE._manifest_sha256(self.manifest),
            "destinations": [{
                "folder": str(self.destination.parent),
                "members": [{
                    "name": self.name,
                    "source": str(self.source),
                    "destination": str(self.destination),
                    "size": self.manifest[0]["size"],
                    "priority": 1,
                }],
            }],
            "detach_after_move": False,
        }
        self.client = FakeQbt({
            "hash": self.digest,
            "state": "stalledUP",
            "progress": 1.0,
            "amount_left": 0,
            "save_path": str(self.legacy),
        }, self.manifest, self.events)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def apply(self) -> dict:
        return MODULE.apply_plan(
            self.payload,
            client=self.client,
            mount_preflight=self.preflight,
            expected_canonical_root=self.canonical,
            allowed_source_roots=(self.canonical, self.legacy),
            timeout=0.1,
            sleep=lambda _: None,
        )

    def assert_all_qbt_mutations_guarded(self) -> None:
        for index, event in enumerate(self.events):
            if event[0] == "qbt":
                self.assertGreater(index, 0)
                self.assertEqual(self.events[index - 1], ("preflight", True))

    def test_confirmation_timeout_scales_for_network_move_size(self) -> None:
        plan = {"members": {"episode.mkv": {"size": 259 * 1024 * 1024}}}

        self.assertEqual(MODULE._confirmation_timeout(plan), 189.5)

    def test_confirmation_timeout_has_floor_and_cap(self) -> None:
        self.assertEqual(MODULE._confirmation_timeout({"members": {}}), 120)
        plan = {"members": {"large.mkv": {"size": 4 * 1024 * 1024 * 1024}}}

        self.assertEqual(MODULE._confirmation_timeout(plan), 1800)

    def test_move_rename_and_keep_non_sukebei_record(self) -> None:
        result = self.apply()

        self.assertEqual(result["status"], "organized_qbt_retained")
        self.assertEqual(self.client.location_calls, [str(self.canonical)])
        self.assertEqual(self.client.rename_calls,
                         [(self.name, "Canonical Title [1Ew0]/episode 01.mkv")])
        self.assertEqual(self.client.delete_calls, [])
        self.assertEqual(self.destination.read_bytes(), b"verified fixture bytes")
        self.assertFalse(self.source.exists())
        self.assertTrue(self.client.rows)
        self.assert_all_qbt_mutations_guarded()

    def test_waits_for_delayed_qbt_rename_confirmation(self) -> None:
        self.client.rename_confirmation_delay = 2

        result = self.apply()

        self.assertEqual(result["status"], "organized_qbt_retained")
        self.assertEqual(self.client.rename_calls,
                         [(self.name, "Canonical Title [1Ew0]/episode 01.mkv")])
        self.assertGreaterEqual(self.client.files_fetches, 4)
        self.assertEqual(self.destination.read_bytes(), b"verified fixture bytes")

    def test_detach_keeps_files_and_absent_hash_restart_is_idempotent(self) -> None:
        self.payload["detach_after_move"] = True

        first = self.apply()
        self.assertTrue(first["detached"])
        self.assertEqual(self.client.delete_calls, [(self.digest, False)])
        self.assertFalse(self.client.rows)
        self.assertEqual(self.destination.read_bytes(), b"verified fixture bytes")
        self.assert_all_qbt_mutations_guarded()
        mutation_count = (len(self.client.location_calls), len(self.client.rename_calls),
                          len(self.client.delete_calls))

        resumed = self.apply()

        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["status"], "detached_verified")
        self.assertEqual(mutation_count, (len(self.client.location_calls),
                                          len(self.client.rename_calls),
                                          len(self.client.delete_calls)))
        self.assertEqual(self.destination.read_bytes(), b"verified fixture bytes")

    def test_already_renamed_qb_item_resumes_then_detaches(self) -> None:
        current = self.canonical / "Canonical Title [1Ew0]" / "episode 01.mkv"
        current.parent.mkdir(parents=True)
        self.source.rename(current)
        self.client.rows[0]["save_path"] = str(self.canonical)
        self.client.file_rows[0]["name"] = "Canonical Title [1Ew0]/episode 01.mkv"
        self.payload["detach_after_move"] = True

        result = self.apply()

        self.assertEqual(result["status"], "detached_verified")
        self.assertEqual(self.client.location_calls, [])
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(self.client.delete_calls, [(self.digest, False)])
        self.assertEqual(current.read_bytes(), b"verified fixture bytes")

    def test_active_record_is_held_before_any_mutating_qb_call(self) -> None:
        self.client.rows[0].update(state="downloading", progress=0.5, amount_left=10)

        with self.assertRaisesRegex(ValueError, "active, incomplete, or uncertain"):
            self.apply()

        self.assertEqual(self.client.location_calls, [])
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(self.client.delete_calls, [])
        self.assertEqual(self.source.read_bytes(), b"verified fixture bytes")

    def test_stopped_uploading_record_is_accepted_only_when_complete(self) -> None:
        self.client.rows[0].update(state="stoppedUP", progress=1.0, amount_left=0)

        result = self.apply()

        self.assertEqual(result["status"], "organized_qbt_retained")
        self.assertEqual(self.client.location_calls, [str(self.canonical)])
        self.assertEqual(self.destination.read_bytes(), b"verified fixture bytes")

    def test_incomplete_stopped_uploading_record_is_held(self) -> None:
        self.client.rows[0].update(state="stoppedUP", progress=0.5, amount_left=10)

        with self.assertRaisesRegex(ValueError, "active, incomplete, or uncertain"):
            self.apply()

        self.assertEqual(self.client.location_calls, [])
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(self.client.delete_calls, [])
        self.assertEqual(self.source.read_bytes(), b"verified fixture bytes")

    def test_full_manifest_mismatch_is_held_without_mutation(self) -> None:
        self.client.file_rows[0]["size"] += 1

        with self.assertRaisesRegex(ValueError, "size or priority changed"):
            self.apply()

        self.assertEqual(self.client.location_calls, [])
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(self.client.delete_calls, [])
        self.assertEqual(self.source.read_bytes(), b"verified fixture bytes")

    def test_save_path_may_be_parent_of_legacy_collection_root(self) -> None:
        parent_save = self.legacy.parent
        qbt_name = f"_hnime/{self.name}"
        manifest = [{"name": qbt_name, "size": self.manifest[0]["size"],
                     "priority": 1}]
        self.payload["save_path"] = str(parent_save)
        self.payload["manifest"] = manifest
        self.payload["manifest_sha256"] = MODULE._manifest_sha256(manifest)
        self.payload["destinations"][0]["members"][0]["name"] = qbt_name
        self.client = FakeQbt({
            "hash": self.digest,
            "state": "stalledUP",
            "progress": 1.0,
            "amount_left": 0,
            "save_path": str(parent_save),
        }, manifest, self.events)

        result = self.apply()

        self.assertEqual(result["status"], "organized_qbt_retained")
        self.assertEqual(self.destination.read_bytes(), b"verified fixture bytes")
        self.assertFalse(self.source.exists())
        self.assert_all_qbt_mutations_guarded()

    def test_payload_rejects_invalid_hash_and_digest_before_qb_calls(self) -> None:
        valid_v2 = dict(self.payload, qbt_hash="b" * 64)
        validated = MODULE.validate_payload(
            valid_v2,
            canonical_root=self.canonical,
            allowed_source_roots=(self.canonical, self.legacy),
        )
        self.assertEqual(validated["qbt_hash"], "b" * 64)

        invalid = dict(self.payload, qbt_hash="not-a-qbt-hash")
        with self.assertRaisesRegex(ValueError, "40 or 64 hexadecimal"):
            MODULE.apply_plan(
                invalid,
                client=self.client,
                mount_preflight=self.preflight,
                expected_canonical_root=self.canonical,
                allowed_source_roots=(self.canonical, self.legacy),
            )
        bad_digest = dict(self.payload, manifest_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "does not match"):
            MODULE.apply_plan(
                bad_digest,
                client=self.client,
                mount_preflight=self.preflight,
                expected_canonical_root=self.canonical,
                allowed_source_roots=(self.canonical, self.legacy),
            )
        self.assertEqual(self.client.location_calls, [])
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(self.client.delete_calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

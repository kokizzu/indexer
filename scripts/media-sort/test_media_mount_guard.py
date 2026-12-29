#!/usr/bin/env python3
"""Focused regression checks for strict mount identity parsing and API pins."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile


SCRIPT = Path(__file__).with_name("media_mount_guard.py")
SPEC = importlib.util.spec_from_file_location("media_mount_guard_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def main() -> None:
    entries = MODULE.parse_mountinfo("\n".join((
        "40 1 0:41 / /media/library rw,relatime - autofs systemd-1 rw,fd=56",
        "41 40 0:83 / /media/library rw,nosuid - fuse.sshfs user@host:/media rw,user_id=1000",
        "42 1 8:32 / /media/Sea\\0408TBG rw - ext4 /dev/sdc rw",
    )))
    active = [row for row in entries if row["mountpoint"] == "/media/library" and row["filesystem"] != "autofs"]
    assert len(active) == 1 and active[0]["source"] == "user@host:/media"
    assert entries[-1]["mountpoint"] == "/media/Sea 8TBG"

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source_mount = root / "source-mount"
        target_mount = root / "target-mount"
        source_mount.mkdir()
        target_mount.mkdir()
        (target_mount / "_ws2sort").mkdir()
        (source_mount / "Downloads").mkdir()
        alias = source_mount / "Downloads" / "_ws2sort"
        alias.symlink_to(target_mount / "_ws2sort", target_is_directory=True)

        device = MODULE._device_text(source_mount.stat().st_dev)
        assert device == MODULE._device_text(target_mount.stat().st_dev)
        manifest = root / "mounts.json"
        manifest.write_text(json.dumps({"version": 1, "mounts": [
            {"mountpoint": str(source_mount), "source": "test-source-a", "filesystem": "ext4"},
            {"mountpoint": str(target_mount), "source": "test-source-b", "filesystem": "ext4"},
        ]}), encoding="utf-8")
        mountinfo = root / "mountinfo"
        mountinfo.write_text("\n".join((
            f"50 1 {device} / {source_mount} rw - ext4 test-source-a rw",
            f"51 1 {device} / {target_mount} rw - ext4 test-source-b rw",
        )), encoding="utf-8")

        rows = MODULE.check_paths([alias], manifest=manifest, mountinfo=mountinfo)
        assert {row["mountpoint"] for row in rows} == {str(source_mount), str(target_mount)}

        original_parse = MODULE.parse_mountinfo
        MODULE.parse_mountinfo = lambda _text: [
            {"id": "50", "device": device, "mountpoint": str(source_mount), "options": "rw",
             "filesystem": "ext4", "source": "test-source-a", "super": "rw"},
            {"id": "51", "device": device, "mountpoint": str(target_mount), "options": "rw",
             "filesystem": "ext4", "source": "test-source-b", "super": "rw"},
        ]
        try:
            with MODULE.PinnedPaths([alias], manifest=manifest) as pinned:
                target = pinned.resolve(alias)
                assert target.resolve() == (target_mount / "_ws2sort").resolve()
                assert str(target).startswith(f"/proc/self/fd/{pinned.fds[str(target_mount)]}/")
        finally:
            MODULE.parse_mountinfo = original_parse

        external_alias = root / "sea8TB-downloads"
        external_alias.symlink_to(target_mount / "_ws2sort", target_is_directory=True)
        rows = MODULE.check_paths([external_alias], manifest=manifest, mountinfo=mountinfo)
        assert [row["mountpoint"] for row in rows] == [str(target_mount)]

        outside = root / "outside"
        outside.mkdir()
        unsafe_alias = source_mount / "Downloads" / "outside"
        unsafe_alias.symlink_to(outside, target_is_directory=True)
        try:
            MODULE.check_paths([unsafe_alias], manifest=manifest, mountinfo=mountinfo)
        except RuntimeError as exc:
            assert "resolves outside configured mounts" in str(exc)
        else:
            raise AssertionError("symlink to an unconfigured path was accepted")

    with tempfile.TemporaryDirectory() as temp:
        manifest = Path(temp) / "mounts.json"
        manifest.write_text(json.dumps({"version": 1, "mounts": [
            {"mountpoint": "/media/library", "source": "user@host:/media", "filesystem": "fuse.sshfs"},
            {"mountpoint": "/media/Sea8TBG", "uuid": "not-a-real-uuid", "filesystem": "ext4"},
        ]}), encoding="utf-8")
        rows = MODULE._load_manifest(manifest)
        assert len(rows) == 2 and rows[0]["mountpoint"] == "/media/library"
        manifest.write_text('{"version":2,"mounts":[]}', encoding="utf-8")
        try:
            MODULE._load_manifest(manifest)
        except RuntimeError as exc:
            assert "invalid version or no mounts" in str(exc)
        else:
            raise AssertionError("invalid mount manifest was accepted")

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        mountpoint = root / "offline-media"
        mountpoint.mkdir()
        hidden_copy = mountpoint / "hidden-copy.mp4"
        hidden_copy.write_bytes(b"must stay untouched")
        manifest = root / "expected.json"
        manifest.write_text(json.dumps({"version": 1, "mounts": [
            {"mountpoint": str(mountpoint), "source": "verified-source", "filesystem": "fuse.sshfs"},
        ]}), encoding="utf-8")
        mountinfo = root / "mountinfo"
        mountinfo.write_text(
            f"70 1 0:77 / {mountpoint} rw - autofs systemd-1 rw,fd=55\n",
            encoding="utf-8",
        )
        try:
            MODULE.check_paths([hidden_copy], manifest=manifest, mountinfo=mountinfo)
        except RuntimeError as exc:
            assert "expected one active mount" in str(exc), exc
            assert "found 0" in str(exc), exc
        else:
            raise AssertionError("underlying files beneath an inactive mountpoint were accepted")
        assert hidden_copy.read_bytes() == b"must stay untouched"

        device = MODULE._device_text(mountpoint.stat().st_dev)
        mountinfo.write_text(
            f"71 1 {device} / {mountpoint} rw - ext4 verified-source rw\n",
            encoding="utf-8",
        )
        for filesystem, source, options, expected in (
            ("xfs", "verified-source", "rw", "filesystem identity mismatch"),
            ("fuse.sshfs", "wrong-source", "rw", "mount source identity mismatch"),
            ("fuse.sshfs", "verified-source", "ro",
             "read-only for a write in this process mount namespace"),
        ):
            mountinfo.write_text(
                f"72 1 {device} / {mountpoint} {options} - {filesystem} {source} {options}\n",
                encoding="utf-8",
            )
            try:
                MODULE.check_paths(
                    [hidden_copy], write=True, manifest=manifest, mountinfo=mountinfo,
                )
            except RuntimeError as exc:
                assert expected in str(exc), (expected, str(exc))
            else:
                raise AssertionError(f"unsafe mount passed the {expected} check")

    original_check = MODULE.check_paths
    original_urlopen = MODULE.urlopen
    request_seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"mounts": [{
                "mountpoint": "/media/library", "filesystem": "fuse.sshfs", "device": "0:83",
            }]}).encode("utf-8")

    def fake_check(paths, write=False, **_kwargs):
        assert list(paths) == ["/media/library"] and write is True
        return [{"mountpoint": "/media/library", "filesystem": "fuse.sshfs", "device": "0:83"}]

    def fake_urlopen(request, timeout):
        request_seen.append((request.full_url, request.method, timeout, json.loads(request.data)))
        return Response()

    try:
        MODULE.check_paths = fake_check
        MODULE.urlopen = fake_urlopen
        result = MODULE.preflight(["/media/library"], True, api_url="http://127.0.0.1:18080")
        assert result[0]["device"] == "0:83"
        assert request_seen == [(
            "http://127.0.0.1:18080/api/media-ops/check-mounts", "POST", 15,
            {"paths": ["/media/library"], "write": True},
        )]
    finally:
        MODULE.check_paths = original_check
        MODULE.urlopen = original_urlopen


if __name__ == "__main__":
    main()

"""Fail-closed media mount identity checks shared by maintained media scripts."""

from __future__ import annotations

from contextlib import AbstractContextManager
import argparse
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


REPO = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = REPO / "state/media-sort/mount-expectations.json"


def manifest_path() -> Path:
    configured = os.environ.get("MEDIA_MOUNT_EXPECTATIONS", "").strip()
    return Path(configured) if configured else DEFAULT_MANIFEST


def _unescape(value: str) -> str:
    for encoded, decoded in ((r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")):
        value = value.replace(encoded, decoded)
    return value


def parse_mountinfo(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError as exc:
            raise ValueError("malformed active mount table") from exc
        if separator < 6 or separator + 3 >= len(fields):
            raise ValueError("malformed active mount table")
        rows.append({
            "id": fields[0],
            "device": fields[2],
            "mountpoint": _unescape(fields[4]),
            "options": fields[5],
            "filesystem": fields[separator + 1],
            "source": _unescape(fields[separator + 2]),
            "super": fields[separator + 3],
        })
    return rows


def _load_manifest(path: Path | None = None) -> list[dict[str, str]]:
    target = path or manifest_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"media mount expectations unavailable or invalid: {target}") from exc
    mounts = raw.get("mounts") if isinstance(raw, dict) and raw.get("version") == 1 else None
    if not isinstance(mounts, list) or not mounts:
        raise RuntimeError(f"media mount expectations have invalid version or no mounts: {target}")
    seen: set[str] = set()
    normalized = []
    for item in mounts:
        if not isinstance(item, dict):
            raise RuntimeError(f"invalid media mount expectation: {target}")
        mountpoint = os.path.normpath(str(item.get("mountpoint", "")))
        source = str(item.get("source", "")).strip()
        uuid = str(item.get("uuid", "")).strip()
        filesystem = str(item.get("filesystem", "")).strip()
        if (
            not os.path.isabs(mountpoint) or mountpoint == "/" or not filesystem
            or bool(source) == bool(uuid) or mountpoint in seen
        ):
            raise RuntimeError(f"invalid or duplicate media mount expectation: {mountpoint}")
        seen.add(mountpoint)
        normalized.append({
            "mountpoint": mountpoint, "source": source, "uuid": uuid, "filesystem": filesystem,
        })
    return normalized


def _device_text(device: int) -> str:
    return f"{os.major(device)}:{os.minor(device)}"


def _uuid_device(uuid: str) -> str:
    device = Path("/dev/disk/by-uuid") / uuid
    try:
        return _device_text(device.stat().st_rdev)
    except OSError as exc:
        raise RuntimeError("expected block device UUID is not accessible") from exc


def _expectation_for(path: Path, expectations: list[dict[str, str]]) -> dict[str, str] | None:
    return max(
        (item for item in expectations
         if path == Path(item["mountpoint"]) or Path(item["mountpoint"]) in path.parents),
        key=lambda item: len(item["mountpoint"]),
        default=None,
    )


def _active_entry(expectation: dict[str, str], entries: list[dict[str, str]], write: bool) -> dict[str, str]:
    mountpoint = expectation["mountpoint"]
    active = [item for item in entries if item["mountpoint"] == mountpoint and item["filesystem"] != "autofs"]
    if len(active) != 1:
        raise RuntimeError(f"expected one active mount at {mountpoint}; found {len(active)}")
    entry = active[0]
    if entry["filesystem"] != expectation["filesystem"]:
        raise RuntimeError(f"filesystem identity mismatch at {mountpoint}")
    if expectation["source"] and entry["source"] != expectation["source"]:
        raise RuntimeError(f"mount source identity mismatch at {mountpoint}")
    if expectation["uuid"] and _uuid_device(expectation["uuid"]) != entry["device"]:
        raise RuntimeError(f"block-device identity mismatch at {mountpoint}")
    if write and ("ro" in entry["options"].split(",") or "ro" in entry["super"].split(",")):
        raise RuntimeError(
            f"mount is read-only for a write in this process mount namespace at {mountpoint}"
        )
    try:
        mount_stat = os.stat(mountpoint)
    except OSError as exc:
        raise RuntimeError(f"expected mountpoint is inaccessible: {mountpoint}") from exc
    if _device_text(mount_stat.st_dev) != entry["device"]:
        raise RuntimeError(f"mounted filesystem does not match active mount entry at {mountpoint}")
    return entry


def check_paths(paths: Iterable[str | Path], write: bool = False,
                *, manifest: Path | None = None,
                mountinfo: Path = Path("/proc/self/mountinfo")) -> list[dict[str, str]]:
    expectations = _load_manifest(manifest)
    try:
        entries = parse_mountinfo(mountinfo.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError("active mount table is unavailable") from exc
    checked: dict[str, dict[str, str]] = {}
    for value in paths:
        raw = os.fspath(value).strip()
        path = Path(os.path.normpath(raw))
        if not path.is_absolute() or path == Path("/"):
            raise RuntimeError(f"media path must be an absolute non-root path: {raw}")
        try:
            resolved = path.resolve(strict=False)
        except OSError as exc:
            raise RuntimeError(f"media path cannot be resolved under expected mountpoint: {path}") from exc
        lexical_expectation = _expectation_for(path, expectations)
        resolved_expectation = _expectation_for(resolved, expectations)
        if resolved_expectation is None:
            raise RuntimeError(f"media path resolves outside configured mounts: {path}")
        mount_expectations = {resolved_expectation["mountpoint"]: resolved_expectation}
        if lexical_expectation is not None:
            mount_expectations[lexical_expectation["mountpoint"]] = lexical_expectation
        mount_entries = {
            mountpoint: _active_entry(item, entries, write)
            for mountpoint, item in mount_expectations.items()
        }
        target_mountpoint = resolved_expectation["mountpoint"]
        target_root = Path(target_mountpoint)
        target_entry = mount_entries[target_mountpoint]
        if resolved != target_root and target_root not in resolved.parents:
            raise RuntimeError(f"media path resolves outside expected mountpoint: {path}")
        probe = resolved
        while not probe.exists() and probe != target_root:
            probe = probe.parent
        if not probe.exists():
            raise RuntimeError(f"no accessible path under expected mountpoint: {target_mountpoint}")
        probe_stat = probe.stat()
        if not stat.S_ISDIR(probe_stat.st_mode):
            probe = probe.parent
            probe_stat = probe.stat()
        if _device_text(probe_stat.st_dev) != target_entry["device"]:
            raise RuntimeError(f"media path crosses another filesystem below {target_mountpoint}")
        required = os.R_OK | os.X_OK | (os.W_OK if write else 0)
        if not os.access(probe, required):
            raise RuntimeError(f"media path access check failed at {probe}")
        for mountpoint, entry in mount_entries.items():
            checked[mountpoint] = {
                "mountpoint": mountpoint,
                "filesystem": entry["filesystem"],
                "device": entry["device"],
            }
    if not checked:
        raise RuntimeError("no media paths were checked")
    return [checked[key] for key in sorted(checked)]


class PinnedPaths(AbstractContextManager["PinnedPaths"]):
    def __init__(self, paths: Iterable[str | Path], write: bool = False,
                 *, manifest: Path | None = None) -> None:
        self.paths = [Path(os.path.normpath(os.fspath(value))) for value in paths]
        self.write = write
        self.manifest = manifest
        self.fds: dict[str, int] = {}
        self.identities: list[dict[str, str]] = []

    def __enter__(self) -> "PinnedPaths":
        self.identities = check_paths(self.paths, self.write, manifest=self.manifest)
        try:
            for item in self.identities:
                mountpoint = item["mountpoint"]
                fd = os.open(mountpoint, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                if _device_text(os.fstat(fd).st_dev) != item["device"]:
                    os.close(fd)
                    raise RuntimeError(f"pinned mount descriptor mismatch at {mountpoint}")
                self.fds[mountpoint] = fd
            self.recheck()
            return self
        except Exception:
            self.close()
            raise

    def resolve(self, path: str | Path) -> Path:
        target = Path(os.path.normpath(os.fspath(path)))
        try:
            resolved = target.resolve(strict=False)
        except OSError as exc:
            raise RuntimeError(f"media path cannot be resolved under an active mount pin: {target}") from exc
        candidates = []
        for mountpoint, fd in self.fds.items():
            root = Path(mountpoint)
            try:
                relative = resolved.relative_to(root)
            except ValueError:
                continue
            candidates.append((len(root.parts), fd, relative))
        if candidates:
            _, fd, relative = max(candidates)
            return Path(f"/proc/self/fd/{fd}") / relative
        raise RuntimeError(f"path has no active mount pin: {target}")

    def recheck(self) -> None:
        current = check_paths(self.paths, self.write, manifest=self.manifest)
        if current != self.identities:
            raise RuntimeError("media mount identity changed while operation was running")
        for mountpoint, fd in self.fds.items():
            expected = next(item["device"] for item in self.identities if item["mountpoint"] == mountpoint)
            if _device_text(os.fstat(fd).st_dev) != expected:
                raise RuntimeError(f"pinned mount changed at {mountpoint}")

    def close(self) -> None:
        for fd in self.fds.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds.clear()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


def preflight(paths: Iterable[str | Path], write: bool = False,
              *, api_url: str | None = None, timeout: float = 15) -> list[dict[str, str]]:
    identities = check_paths(paths, write)
    endpoint = (api_url or os.environ.get("MEDIA_OPS_URL", "http://127.0.0.1:18080")).strip().rstrip("/")
    if not endpoint:
        raise RuntimeError("MEDIA_OPS_URL is required for media mount preflight")
    request = Request(
        endpoint + "/api/media-ops/check-mounts",
        data=json.dumps({"paths": [item["mountpoint"] for item in identities], "write": write}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"Indexer mount preflight failed: {type(exc).__name__}") from exc
    returned = result.get("mounts") if isinstance(result, dict) else None
    if not isinstance(returned, list):
        raise RuntimeError("Indexer mount preflight returned an invalid response")
    normalized = sorted(
        ({"mountpoint": str(row.get("mountpoint", "")), "filesystem": str(row.get("filesystem", "")),
          "device": str(row.get("device", ""))} for row in returned if isinstance(row, dict)),
        key=lambda item: item["mountpoint"],
    )
    if normalized != identities:
        raise RuntimeError("Indexer and local mount identities differ")
    return identities


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", action="append", default=[], help="absolute media path; defaults to all manifest mountpoints")
    parser.add_argument("--write", action="store_true", help="require read-write mounts")
    parser.add_argument("--local-only", action="store_true", help="skip the Indexer service descriptor pin")
    args = parser.parse_args(argv)
    try:
        paths = args.path or [item["mountpoint"] for item in _load_manifest()]
        identities = (
            check_paths(paths, args.write)
            if args.local_only else preflight(paths, args.write)
        )
        for item in identities:
            print(f"MOUNT_OK\t{item['mountpoint']}\t{item['filesystem']}\t{item['device']}")
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"MOUNT_BLOCKED\t{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

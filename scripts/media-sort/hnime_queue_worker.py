#!/usr/bin/env python3
"""Apply one exact HCollection qB plan without decoding or deleting media."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import time
from typing import Any, Callable, Iterable


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sort_finished_qbt_current as sorter
from media_mount_guard import preflight as default_mount_preflight


CANONICAL_ROOT = Path("/media/kyz/sshflashtor/_hnime")
LEGACY_ROOTS = (Path("/media/kyz/sshhlashtor/_hnime"),)
HASH_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$", re.IGNORECASE)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
COMPLETED_STATES = {
    "forcedup", "pausedup", "queuedup", "stalledup", "stoppedup", "uploading",
}
CONFIRMATION_TIMEOUT_MIN_SECONDS = 120
CONFIRMATION_TIMEOUT_MAX_SECONDS = 1800
CONFIRMATION_TIMEOUT_HEADROOM_SECONDS = 60
CONFIRMATION_TRANSFER_BYTES_PER_SECOND = 2 * 1024 * 1024

MountPreflight = Callable[[Iterable[str | Path], bool], Any]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _absolute_path(value: Any, label: str) -> Path:
    raw = str(value or "")
    path = Path(raw)
    if not path.is_absolute() or path == Path("/"):
        raise ValueError(f"{label} must be an absolute non-root path")
    return Path(os.path.normpath(path))


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _relative_file(value: Any, label: str) -> str:
    name = str(value or "")
    relative = PurePosixPath(name)
    if (
        not name or "\\" in name or "\x00" in name or relative.is_absolute()
        or not relative.parts or "." in relative.parts or ".." in relative.parts
        or relative.as_posix() != name
    ):
        raise ValueError(f"{label} must be a safe qB-relative file path")
    return name


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if result < 0 or str(value).strip() != str(result):
        raise ValueError(f"{label} must be a nonnegative integer")
    return result


def _normalise_manifest(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, list) or not values:
        raise ValueError("qB full manifest is missing or empty")
    rows = []
    for entry in values:
        if not isinstance(entry, dict):
            raise ValueError("manifest contains a non-object entry")
        rows.append({
            "name": _relative_file(entry.get("name"), "manifest name"),
            "size": _integer(entry.get("size"), "manifest size"),
            "priority": _integer(entry.get("priority", 1), "manifest priority"),
        })
    rows.sort(key=lambda row: (row["name"].casefold(), row["name"],
                               row["size"], row["priority"]))
    names = [row["name"] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError("manifest contains duplicate member paths")
    return rows


def _manifest_sha256(rows: list[dict[str, Any]]) -> str:
    import hashlib

    return hashlib.sha256(_json_bytes(rows)).hexdigest()


def validate_payload(
    payload: Any,
    *,
    canonical_root: str | Path = CANONICAL_ROOT,
    allowed_source_roots: Iterable[str | Path] | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("input must be one JSON object")
    digest = str(payload.get("qbt_hash") or "").lower()
    if not HASH_RE.fullmatch(digest):
        raise ValueError("qB hash must be exactly 40 or 64 hexadecimal characters")
    expected_root = _absolute_path(canonical_root, "expected canonical root")
    root = _absolute_path(payload.get("canonical_root"), "canonical_root")
    if root != expected_root:
        raise ValueError(f"canonical_root must be {expected_root}")
    save_path = _absolute_path(payload.get("save_path"), "save_path")
    manifest = _normalise_manifest(payload.get("manifest"))
    manifest_digest = str(payload.get("manifest_sha256") or "").lower()
    if not SHA256_RE.fullmatch(manifest_digest):
        raise ValueError("manifest_sha256 must be exactly 64 hexadecimal characters")
    if _manifest_sha256(manifest) != manifest_digest:
        raise ValueError("planned manifest SHA-256 does not match its exact members")
    source_path = _absolute_path(payload.get("source_path"), "source_path")
    detach_after_move = payload.get("detach_after_move")
    if not isinstance(detach_after_move, bool):
        raise ValueError("detach_after_move must be a boolean")

    source_roots = tuple(
        _absolute_path(value, "allowed source root")
        for value in (allowed_source_roots if allowed_source_roots is not None
                      else (root, *LEGACY_ROOTS))
    )
    if not source_roots:
        raise ValueError("at least one expected Hnime source root is required")
    if not any(_is_under(source_path, source_root) for source_root in source_roots):
        raise ValueError("source_path escapes expected Hnime roots")
    members: dict[str, dict[str, Any]] = {}
    destinations: set[Path] = set()
    sources: set[Path] = set()
    for layout in payload.get("destinations", []):
        if not isinstance(layout, dict) or not isinstance(layout.get("members"), list):
            raise ValueError("destinations must contain member arrays")
        for member in layout["members"]:
            if not isinstance(member, dict):
                raise ValueError("destination members must be objects")
            name = _relative_file(member.get("name"), "destination member name")
            if name in members:
                raise ValueError(f"duplicate destination member: {name}")
            source = _absolute_path(member.get("source"), f"source for {name}")
            destination = _absolute_path(member.get("destination"), f"destination for {name}")
            if not _is_under(destination, root) or destination == root:
                raise ValueError(f"destination escapes canonical root: {destination}")
            if not any(_is_under(source, source_root) for source_root in source_roots):
                raise ValueError(f"source escapes expected Hnime roots: {source}")
            if source in sources or destination in destinations:
                raise ValueError("duplicate source or destination paths are not allowed")
            size = _integer(member.get("size"), f"member size for {name}")
            priority = _integer(member.get("priority", 1), f"member priority for {name}")
            members[name] = {
                "name": name,
                "source": source,
                "destination": destination,
                "size": size,
                "priority": priority,
            }
            sources.add(source)
            destinations.add(destination)
    if not members:
        raise ValueError("plan has no exact destination members")
    manifest_by_name = {entry["name"]: entry for entry in manifest}
    if not set(members).issubset(manifest_by_name):
        raise ValueError("destination member is absent from the full qB manifest")
    for name, member in members.items():
        expected = manifest_by_name[name]
        if (member["size"], member["priority"]) != (expected["size"], expected["priority"]):
            raise ValueError(f"destination metadata disagrees with manifest: {name}")
        try:
            source_relative = member["source"].relative_to(save_path).as_posix()
        except ValueError as exc:
            raise ValueError(f"source is outside the planned qB save path: {name}") from exc
        if source_relative != name:
            raise ValueError(f"source path does not match its qB manifest member: {name}")

    name_targets: dict[str, str] = {}
    for row in manifest:
        name = row["name"]
        target = members.get(name)
        aliases = {name}
        if target is not None:
            aliases.add(target["destination"].relative_to(root).as_posix())
        for alias in aliases:
            previous = name_targets.setdefault(alias, name)
            if previous != name:
                raise ValueError("qB rename paths overlap another manifest member")
    for member in members.values():
        for other in members.values():
            if member is not other and member["source"] == other["destination"]:
                raise ValueError("one member source overlaps another member destination")

    return {
        "qbt_hash": digest,
        "source_path": source_path,
        "save_path": save_path,
        "canonical_root": root,
        "manifest": manifest,
        "manifest_sha256": manifest_digest,
        "members": members,
        "detach_after_move": detach_after_move,
        "source_roots": source_roots,
    }


def _progress(stage: str, **values: Any) -> None:
    fields = " ".join(f"{key}={value}" for key, value in values.items())
    print(f"HNIME_WORKER stage={stage}" + (f" {fields}" if fields else ""),
          file=sys.stderr, flush=True)


def _guard(
    plan: dict[str, Any], mount_preflight: MountPreflight, write: bool,
    extra: Iterable[Path] = (),
) -> None:
    paths = [plan["save_path"], plan["canonical_root"]]
    paths.extend(member["source"] for member in plan["members"].values())
    paths.extend(member["destination"] for member in plan["members"].values())
    paths.extend(extra)
    unique = sorted({Path(os.path.normpath(path)) for path in paths}, key=str)
    mount_preflight(unique, write)


def _assert_no_symlink(path: Path, root: Path) -> None:
    if not _is_under(path, root):
        raise ValueError(f"path is outside its verified root: {path}")
    current = root
    if current.is_symlink():
        raise ValueError(f"symlink root is not allowed: {root}")
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink path is not allowed: {current}")


def _file_size(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"expected a regular non-symlink file: {path}")
    return info.st_size


def _normalise_qbt_files(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, list) or not values:
        raise ValueError("qB full file list is missing")
    rows = []
    for entry in values:
        if not isinstance(entry, dict):
            raise ValueError("qB file list contains a non-object entry")
        rows.append({
            "name": _relative_file(entry.get("name"), "qB file name"),
            "size": _integer(entry.get("size"), "qB file size"),
            "priority": _integer(entry.get("priority", 1), "qB file priority"),
        })
    rows.sort(key=lambda row: (row["name"].casefold(), row["name"],
                               row["size"], row["priority"]))
    names = [row["name"] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError("qB full file list contains duplicate paths")
    return rows


def _torrent_row(client: Any, plan: dict[str, Any]) -> dict[str, Any] | None:
    rows = client.info(plan["qbt_hash"])
    matches = [row for row in rows if str(row.get("hash") or "").lower() == plan["qbt_hash"]]
    if len(matches) > 1:
        raise ValueError("qB returned duplicate records for the exact hash")
    return matches[0] if matches else None


def _assert_completed(row: dict[str, Any], digest: str) -> Path:
    if str(row.get("hash") or "").lower() != digest:
        raise ValueError("qB exact-hash record changed")
    try:
        complete = float(row.get("progress")) >= 1.0 and int(row.get("amount_left")) == 0
    except (TypeError, ValueError):
        complete = False
    state = str(row.get("state") or "").casefold()
    if not complete or state not in COMPLETED_STATES:
        raise ValueError(f"qB item is active, incomplete, or uncertain (state={state or 'missing'})")
    save_path = _absolute_path(row.get("save_path"), "qB save_path")
    return save_path


def _qbt_name_map(plan: dict[str, Any], qbt_rows: list[dict[str, Any]]) -> dict[str, str]:
    expected = {row["name"]: row for row in plan["manifest"]}
    actual = {row["name"]: row for row in qbt_rows}
    if len(actual) != len(plan["manifest"]):
        raise ValueError("qB full manifest count differs from the stored plan")
    used: set[str] = set()
    current_by_original: dict[str, str] = {}
    for original, expected_row in expected.items():
        member = plan["members"].get(original)
        aliases = {original}
        if member is not None:
            aliases.add(member["destination"].relative_to(plan["canonical_root"]).as_posix())
        matches = [name for name in aliases if name in actual]
        if len(matches) != 1:
            raise ValueError(f"qB manifest member is absent or ambiguous: {original}")
        current_name = matches[0]
        current_row = actual[current_name]
        if (current_row["size"], current_row["priority"]) != (
            expected_row["size"], expected_row["priority"],
        ):
            raise ValueError(f"qB member size or priority changed: {original}")
        if current_name in used:
            raise ValueError("qB rename mapping is not one-to-one")
        used.add(current_name)
        current_by_original[original] = current_name
    if used != set(actual):
        raise ValueError("qB full manifest contains unexpected members")
    return current_by_original


def _read_qbt_files(client: Any, plan: dict[str, Any]) -> list[dict[str, Any]]:
    return _normalise_qbt_files(client.files(plan["qbt_hash"]))


def _wait_for_row(
    client: Any, plan: dict[str, Any], *, save_path: Path,
    timeout: float, sleep: Callable[[float], None],
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, str]]:
    deadline = time.monotonic() + timeout
    last_reason = "qB confirmation pending"
    while True:
        row = _torrent_row(client, plan)
        if row is None:
            raise ValueError("qB record disappeared before the detach stage")
        try:
            observed_path = _assert_completed(row, plan["qbt_hash"])
            if observed_path != save_path:
                last_reason = "qB save path confirmation pending"
            else:
                files = _read_qbt_files(client, plan)
                mapping = _qbt_name_map(plan, files)
                return row, files, mapping
        except ValueError as exc:
            last_reason = str(exc)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"qB did not confirm the exact completed plan: {last_reason}")
        sleep(0.25)


def _wait_for_member_rename(
    client: Any, plan: dict[str, Any], *, original: str, destination: str,
    timeout: float, sleep: Callable[[float], None],
) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    last_reason = "qB rename confirmation pending"
    while True:
        row = _torrent_row(client, plan)
        if row is None:
            raise ValueError("qB record disappeared before rename confirmation")
        try:
            observed_path = _assert_completed(row, plan["qbt_hash"])
            if observed_path != plan["canonical_root"]:
                last_reason = "qB canonical save path changed during rename"
            else:
                # qB file-list propagation can lag the rename request. Do not
                # let the client cache pin this poll loop to the first stale view.
                client.invalidate_files(plan["qbt_hash"])
                files = _read_qbt_files(client, plan)
                mapping = _qbt_name_map(plan, files)
                current = mapping[original]
                if current == destination:
                    return mapping
                if current != original:
                    raise ValueError(f"qB member has an unplanned name: {current}")
                last_reason = "qB has not confirmed the requested rename yet"
        except ValueError as exc:
            last_reason = str(exc)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"qB did not confirm member rename: {last_reason}")
        sleep(0.25)


def _verify_source_ready(
    plan: dict[str, Any], current_path: Path, mapping: dict[str, str],
    mount_preflight: MountPreflight,
) -> None:
    _guard(plan, mount_preflight, False)
    physical_root = current_path
    for member in plan["members"].values():
        original = member["name"]
        current_name = mapping[original]
        current_file = physical_root / PurePosixPath(current_name)
        expected_root = next(
            (root for root in plan["source_roots"] if _is_under(current_file, root)),
            None,
        )
        if expected_root is None:
            raise ValueError(f"qB member path escaped expected Hnime roots: {current_file}")
        _assert_no_symlink(current_file, expected_root)
        size = _file_size(current_file)
        if size != member["size"]:
            raise ValueError(f"qB source file is missing or size-mismatched: {current_file}")
        destination = member["destination"]
        if current_name != destination.relative_to(plan["canonical_root"]).as_posix():
            _assert_no_symlink(destination, plan["canonical_root"])
            if destination.exists():
                raise FileExistsError(f"destination already exists before qB rename: {destination}")
        if current_path == plan["save_path"]:
            source_size = _file_size(member["source"])
            if source_size != member["size"]:
                raise ValueError(f"planned source file is missing or size-mismatched: {member['source']}")


def _verify_outputs(plan: dict[str, Any], mount_preflight: MountPreflight) -> int:
    _guard(plan, mount_preflight, False)
    root = plan["canonical_root"]
    verified = 0
    for member in plan["members"].values():
        source = member["source"]
        destination = member["destination"]
        _assert_no_symlink(destination, root)
        size = _file_size(destination)
        if size != member["size"]:
            raise ValueError(f"destination is missing or size-mismatched: {destination}")
        if source != destination:
            source_root = next(root for root in plan["source_roots"] if _is_under(source, root))
            _assert_no_symlink(source, source_root)
            if _file_size(source) is not None:
                raise ValueError(f"source still exists after qB organization: {source}")
        verified += 1
    return verified


def _delete_keep_files(client: Any, digest: str) -> None:
    client.delete(digest, delete_files=False)


def _confirmation_timeout(plan: dict[str, Any]) -> float:
    total_bytes = sum(
        max(0, int(member.get("size") or 0))
        for member in plan.get("members", {}).values()
    )
    estimate = CONFIRMATION_TIMEOUT_HEADROOM_SECONDS + (
        total_bytes / CONFIRMATION_TRANSFER_BYTES_PER_SECOND
    )
    return float(max(
        CONFIRMATION_TIMEOUT_MIN_SECONDS,
        min(CONFIRMATION_TIMEOUT_MAX_SECONDS, estimate),
    ))


def apply_plan(
    payload: Any,
    *,
    client: Any,
    mount_preflight: MountPreflight = default_mount_preflight,
    expected_canonical_root: str | Path = CANONICAL_ROOT,
    allowed_source_roots: Iterable[str | Path] | None = None,
    timeout: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    plan = validate_payload(
        payload,
        canonical_root=expected_canonical_root,
        allowed_source_roots=allowed_source_roots,
    )
    digest = plan["qbt_hash"]
    if timeout is None:
        timeout = _confirmation_timeout(plan)
        _progress("confirmation-timeout", seconds=f"{timeout:.1f}")
    _progress("validated", hash=digest)
    row = _torrent_row(client, plan)
    if row is None:
        if not plan["detach_after_move"]:
            raise ValueError("qB hash is absent but detach_after_move is false")
        verified = _verify_outputs(plan, mount_preflight)
        _progress("resume-detached-verified", files=verified)
        return {"ok": True, "status": "detached_verified", "qbt_hash": digest,
                "files_verified": verified, "detached": True, "resumed": True}

    current_path = _assert_completed(row, digest)
    if current_path not in {plan["save_path"], plan["canonical_root"]}:
        raise ValueError("qB save path differs from both planned source and canonical root")
    qbt_files = _read_qbt_files(client, plan)
    mapping = _qbt_name_map(plan, qbt_files)
    if current_path != plan["canonical_root"] and any(
        mapping[name] != name for name in mapping
    ):
        raise ValueError("qB manifest has renamed members before canonical move")
    _verify_source_ready(plan, current_path, mapping, mount_preflight)

    if current_path != plan["canonical_root"]:
        _guard(plan, mount_preflight, True)
        _progress("set-location", destination=plan["canonical_root"])
        client.set_location(digest, plan["canonical_root"])
        row, qbt_files, mapping = _wait_for_row(
            client, plan, save_path=plan["canonical_root"], timeout=timeout,
            sleep=sleep,
        )
    else:
        _progress("location-already-canonical")

    _verify_source_ready(plan, plan["canonical_root"], mapping, mount_preflight)
    for original, member in plan["members"].items():
        destination_name = member["destination"].relative_to(plan["canonical_root"]).as_posix()
        current_name = mapping[original]
        if current_name == destination_name:
            _progress("rename-already-confirmed", member=original)
            continue
        if current_name != original:
            raise ValueError(f"qB member has an unplanned name: {current_name}")
        current_file = plan["canonical_root"] / PurePosixPath(current_name)
        target_file = member["destination"]
        _guard(plan, mount_preflight, True, (current_file, target_file))
        _assert_no_symlink(current_file, plan["canonical_root"])
        _assert_no_symlink(target_file, plan["canonical_root"])
        if _file_size(current_file) != member["size"]:
            raise ValueError(f"qB rename source changed before request: {current_file}")
        if target_file.exists():
            raise FileExistsError(f"qB rename destination is occupied: {target_file}")
        _progress("rename-file", source=current_name, destination=destination_name)
        client.rename_file(digest, current_name, destination_name)
        mapping = _wait_for_member_rename(
            client, plan, original=original, destination=destination_name,
            timeout=timeout, sleep=sleep,
        )
        _progress("rename-confirmed", member=original)

    verified = _verify_outputs(plan, mount_preflight)
    _progress("destinations-verified", files=verified)
    if not plan["detach_after_move"]:
        return {"ok": True, "status": "organized_qbt_retained", "qbt_hash": digest,
                "files_verified": verified, "detached": False, "resumed": False}

    _guard(plan, mount_preflight, True)
    _progress("detach-keep-files", hash=digest)
    _delete_keep_files(client, digest)
    deadline = time.monotonic() + timeout
    while _torrent_row(client, plan) is not None:
        if time.monotonic() >= deadline:
            raise TimeoutError("qB did not confirm detach with files kept")
        sleep(0.25)
    verified = _verify_outputs(plan, mount_preflight)
    _progress("detach-confirmed", files=verified)
    return {"ok": True, "status": "detached_verified", "qbt_hash": digest,
            "files_verified": verified, "detached": True, "resumed": False}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        plan = validate_payload(payload)
        client = sorter.QbtClient()
        result = apply_plan(payload, client=client)
        result.update({
            "source_path": str(plan["source_path"]),
            "destination_scope": str(plan["canonical_root"]),
            "changed": any(member["source"] != member["destination"]
                           for member in plan["members"].values()),
            "qbt_removed": bool(result.get("detached")),
            "detail": str(result.get("status") or "Hnime manifest verified"),
        })
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:
        _progress("failed", error=type(exc).__name__)
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False,
                         sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

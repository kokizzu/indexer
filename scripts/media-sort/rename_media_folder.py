#!/usr/bin/env python3
"""Apply an exact, resumable directory rename without inspecting media content."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO = SCRIPT_DIR.parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import media_integrity_gate as gate
import sort_finished_qbt_current as sorter
from media_mount_guard import PinnedPaths


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".folder-rename-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def inventory(folder: Path) -> list[dict[str, Any]]:
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError(f"source is not a real directory: {folder}")
    entries: list[dict[str, Any]] = []
    for path in sorted(folder.rglob("*"), key=lambda item: item.as_posix().casefold()):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"symbolic link requires separate review: {path}")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"non-regular file requires separate review: {path}")
        entries.append({
            "relative_path": path.relative_to(folder).as_posix(),
            "size_bytes": info.st_size,
            "mtime_ns": info.st_mtime_ns,
        })
    if not entries:
        raise ValueError(f"source directory is empty: {folder}")
    return entries


def check_ownership(source: Path, destination: Path, infos: list[dict[str, Any]]) -> None:
    client = None
    for info in infos:
        # Rootless batches report the entire shared save directory as content.
        parent = source.parent
        if (Path(info.get("content_path") or "") == parent
                and Path(info.get("save_path") or "") == parent and info.get("hash")):
            if client is None:
                client = sorter.QbtClient()
            files = client.files(info["hash"])
            if not files:
                raise ValueError("missing shared-root qB manifest")
            for entry in files:
                relative = Path(entry.get("name") or "")
                if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("invalid shared-root qB member")
                if relative.parts[0].casefold() in {source.name.casefold(), destination.name.casefold()}:
                    raise ValueError(f"qB owns source or destination member: {relative}")
            continue
        if sorter.qbt_owns_path(info, source):
            raise ValueError(f"qB owns source directory; use qB-native move: {source}")
        if sorter.qbt_owns_path(info, destination):
            raise ValueError(f"qB owns destination directory: {destination}")


def build_plan(source: Path, destination: Path, qbt_infos: list[dict[str, Any]]) -> dict[str, Any]:
    source = source.absolute()
    destination = destination.absolute()
    if source.parent != destination.parent:
        raise ValueError("rename-only operation must remain within one parent directory")
    if source == destination or not destination.name or destination.name in {".", ".."}:
        raise ValueError("destination must be a distinct sibling directory")
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    check_ownership(source, destination, qbt_infos)
    return {
        "version": 1,
        "source": str(source),
        "destination": str(destination),
        "entries": inventory(source),
        "applied": False,
    }


def current_matches(folder: Path, expected: list[dict[str, Any]]) -> None:
    if inventory(folder) != expected:
        raise ValueError(f"folder contents or file metadata changed since plan: {folder}")


def carry_receipt_identities(source: Path, destination: Path, pinned: Path, entries: list[dict[str, Any]]) -> None:
    # Only the parent was renamed. Reuse a digest only if the old path's
    # device, inode, size, mtime and ctime still match the pinned file.
    database = gate.ROOT.absolute() / "receipts.sqlite"
    if not database.is_file():
        return
    matches = []
    with sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=5) as db:
        for entry in entries:
            relative = entry["relative_path"]
            info = (pinned / relative).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != entry["size_bytes"] or info.st_mtime_ns != entry["mtime_ns"]:
                continue
            digest = gate.identity_digest(db, source / relative, info)
            if digest:
                matches.append((destination / relative, info, digest))
        for path, info, digest in matches:
            gate.remember_file_identity(db, path, info, digest)


def apply(plan_path: Path) -> None:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan.get("version") != 1:
        raise ValueError("unsupported folder-rename plan version")
    source = Path(plan["source"])
    destination = Path(plan["destination"])
    expected = plan["entries"]
    sorter.preflight_media_paths([source, destination], True)
    if not source.exists() and destination.is_dir():
        current_matches(destination, expected)
        plan["applied"] = True
        atomic_json(plan_path, plan)
        print(f"ALREADY_APPLIED\t{source}\t{destination}")
        return
    if destination.exists():
        raise FileExistsError(f"destination appeared after planning: {destination}")
    qbt_infos = sorter.QbtClient().info()
    check_ownership(source, destination, qbt_infos)
    current_matches(source, expected)
    with PinnedPaths([source, destination], write=True) as pinned:
        pinned_source = pinned.resolve(source)
        pinned_destination = pinned.resolve(destination)
        if pinned_destination.exists():
            raise FileExistsError(f"destination appeared before apply: {destination}")
        current_matches(pinned_source, expected)
        pinned_source.rename(pinned_destination)
        pinned.recheck()
        try:
            carry_receipt_identities(source, destination, pinned_destination, expected)
        except (OSError, sqlite3.Error) as exc:
            print(f"Receipt cache unavailable after successful rename: {exc}", file=sys.stderr)
        pinned.recheck()
    plan["applied"] = True
    atomic_json(plan_path, plan)
    print(f"RENAMED\t{source}\t{destination}\tfiles={len(expected)}")


def verify(plan_path: Path) -> None:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    source = Path(plan["source"])
    destination = Path(plan["destination"])
    if source.exists() or not destination.is_dir():
        raise ValueError(f"rename outcome is incomplete: {source} -> {destination}")
    current_matches(destination, plan["entries"])
    print(f"VERIFIED\t{destination}\tfiles={len(plan['entries'])}")


def alias_coverage(database: Path, plan: dict, token=None, *, scheduled: Path | None = None) -> dict:
    """Supersede only a duplicate unknown-total reminder; never move files."""
    src, dst = Path(plan["source"]), Path(plan["destination"])
    unknown = "Contiguous so far; authoritative total unknown"
    reason = unknown
    if (plan.get("version") != 1 or plan.get("applied") is not True
            or not src.is_absolute() or src.parent != dst.parent or ".." in src.parts):
        raise ValueError("expected applied sibling rename")
    if scheduled is not None:
        # Reuse the verified manifest from clearing =check, not a new scan as proof of history.
        marker = re.fullmatch(r"(.+) S\d{2} \d{4} \[([1-9]\d{0,2})of([1-9]\d{0,2})Ew0\]", scheduled.name)
        if (not marker or src != Path(str(dst) + "=check")
                or scheduled.with_name(scheduled.name.replace("of" + marker[3] + "Ew0]", "of_w0]")) != dst):
            raise ValueError("expected sibling total update after verification")
        count, total = int(marker[2]), int(marker[3])
        pattern = re.compile(r"\[SubsPlease\] " + re.escape(marker[1]) + r" - (\d{2,3}) \(\d+p\) \[[0-9A-F]{8}\]\.mkv")
        matches = [pattern.fullmatch(entry["relative_path"]) for entry in plan["entries"]]
        if not count < total or not all(matches) or sorted(int(m[1]) for m in matches) != list(range(1, count + 1)):
            raise ValueError("expected contiguous verified season")
        remaining = ",".join(map(str, range(count + 1, total + 1)))
        reason = f"Unqueued: none; scheduled: {remaining}; qB: none; stalled 7d: none; verify library aliases and total"
        src, dst = dst, scheduled
    else:
        title = re.fullmatch(r"(.+)( S\d{2} \[\d+of_w0\])", src.name)
        if not title or not dst.name.startswith(title[1] + ", ") or not dst.name.endswith(title[2]):
            raise ValueError("expected applied sibling alias expansion with unchanged season marker")
    mode = "ro" if token is None else "rw"
    with PinnedPaths([src, dst], write=token is not None) as pins, sqlite3.connect(
            database.absolute().as_uri() + "?mode=" + mode, uri=True) as db:
        old, new = pins.resolve(src), pins.resolve(dst)
        if old.resolve() != src or new.resolve(strict=True) != dst:
            raise ValueError("unexpected path alias")
        try:
            old.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("source folder still exists")
        current_matches(new, plan["entries"])
        pins.recheck()
        db.execute("BEGIN" if token is None else "BEGIN IMMEDIATE")
        moves = db.execute("""SELECT run_id,created_at FROM media_ops_moves
            WHERE source_path=? AND destination_path=? AND destination_scope=? AND indexed=1
              AND run_id LIKE 'external-path-%' AND item_id='reconcile'""",
                           (str(src), str(dst), str(dst))).fetchall()
        rows = [db.execute("""SELECT generation,updated_at FROM media_ops_followups
            WHERE scope=? AND lane='episode-coverage' AND state='review'
              AND reason=?""", (str(folder), expected)).fetchone()
                for folder, expected in ((src, unknown), (dst, reason))]
        if len(moves) != 1 or not all(rows):
            raise ValueError("missing unique indexed rename or matching coverage reviews")
        before, moved, after = (datetime.fromisoformat(t.replace("Z", "+00:00"))
                                for t in (rows[0][1], moves[0][1], rows[1][1]))
        if not before < moved < after:
            raise ValueError("review timestamps do not bracket rename")
        digest = hashlib.sha256(json.dumps([plan, str(dst), reason, moves, rows], sort_keys=True).encode()).hexdigest()
        result = dict(supersede=str(src), retain=str(dst), lane="episode-coverage", move=moves[0], reviews=rows)
        if token is None:
            return dict(result, token=digest)
        if token != digest:
            raise ValueError("coverage changed since preview")
        updated = db.execute("""UPDATE media_ops_followups SET state='superseded',
            generation=generation+1, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE scope=? AND lane='episode-coverage' AND state='review' AND generation=?""",
                             (str(src), rows[0][0]))
        if updated.rowcount != 1:
            raise ValueError("expected one source review")
        pins.recheck()
        return dict(result, applied=True)


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] in {"coverage-plan", "coverage-apply"}:
        token = os.environ.get("MEDIA_REVIEW_TOKEN", "") if argv[1] == "coverage-apply" else None
        plan = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        scope = os.environ.get("MEDIA_REVIEW_SCOPE")
        print(json.dumps(alias_coverage(Path(argv[3]), plan, token, scheduled=Path(scope) if scope else None)))
        return 0
    if len(argv) == 5 and argv[1] == "plan":
        source, destination, plan_path = map(Path, argv[2:])
        try:
            sorter.preflight_media_paths([source, destination], False)
            value = build_plan(source, destination, sorter.QbtClient().info())
            atomic_json(plan_path, value)
            print(f"PLAN\t{source}\t{destination}\tfiles={len(value['entries'])}\t{plan_path}")
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    if len(argv) == 3 and argv[1] in {"apply", "verify"}:
        try:
            plan_path = Path(argv[2])
            if argv[1] == "apply":
                apply(plan_path)
            else:
                verify(plan_path)
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    print("usage: rename_media_folder.py plan SOURCE DESTINATION PLAN | apply PLAN | verify PLAN", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

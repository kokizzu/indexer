#!/usr/bin/env python3
"""Move the retired movie-ops tree into indexer state with resumable verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


DEFAULT_SOURCE = Path("/media/kyz/sshglashtor/movie-ops")
DEFAULT_DESTINATION = Path("state/media-sort/legacy-movie-ops")
DEFAULT_ALIAS = Path("/home/kyz/go/src/movie-ops")
DEFAULT_PLAN = Path("state/media-sort/movie-ops-relocation.json")
CHUNK_SIZE = 1024 * 1024
PROGRESS_BYTES = 512 * 1024 * 1024


def sha256_file(path: Path, progress: dict[str, int] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(block)
            if progress is not None:
                progress["bytes"] += len(block)
                now = time.monotonic()
                if progress["bytes"] >= progress["next"] or now - progress["last"] >= 30:
                    print(f"hashed {progress['bytes']} bytes", flush=True)
                    progress["next"] = progress["bytes"] + PROGRESS_BYTES
                    progress["last"] = now
    return digest.hexdigest()


def collect_tree(root: Path, show_progress: bool = False) -> list[dict[str, Any]]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"expected a real directory: {root}")
    entries: list[dict[str, Any]] = []
    pending = [root]
    progress = {"bytes": 0, "next": PROGRESS_BYTES, "last": time.monotonic()} if show_progress else None
    while pending:
        current = pending.pop()
        children = sorted(os.scandir(current), key=lambda entry: entry.name, reverse=True)
        for child in children:
            path = Path(child.path)
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            item: dict[str, Any] = {
                "path": relative,
                "mode": stat.S_IMODE(info.st_mode),
                "size": info.st_size if stat.S_ISREG(info.st_mode) else 0,
            }
            if stat.S_ISDIR(info.st_mode):
                item["kind"] = "directory"
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                item["kind"] = "file"
                item["sha256"] = sha256_file(path, progress)
            elif stat.S_ISLNK(info.st_mode):
                item["kind"] = "symlink"
                item["target"] = os.readlink(path)
            else:
                raise ValueError(f"unsupported special file; refusing to omit it: {path}")
            entries.append(item)
    entries.sort(key=lambda entry: entry["path"])
    return entries


def atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(payload, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def resolve_paths(repo: Path, source: Path, destination: str, alias: Path) -> tuple[Path, Path, Path]:
    repo = repo.resolve(strict=True)
    source = source.resolve(strict=True)
    relative_destination = Path(destination)
    if relative_destination.is_absolute() or ".." in relative_destination.parts:
        raise ValueError(f"destination must stay inside the indexer checkout: {destination}")
    resolved_destination = (repo / relative_destination).resolve(strict=False)
    if not resolved_destination.is_relative_to(repo):
        raise ValueError(f"destination escapes the indexer checkout: {destination}")
    alias = alias.absolute()
    if source == resolved_destination or source.is_relative_to(resolved_destination) or resolved_destination.is_relative_to(source):
        raise ValueError("source and destination must be disjoint")
    return source, resolved_destination, alias


def check_alias(alias: Path, source: Path, expected: str | None = None) -> str:
    if not alias.is_symlink():
        raise ValueError(f"expected the old checkout alias to remain a symlink: {alias}")
    target = os.readlink(alias)
    if expected is not None and target != expected:
        raise ValueError(f"checkout alias changed since plan: {alias}")
    if (alias.parent / target).resolve(strict=False) != source:
        raise ValueError(f"checkout alias no longer points to the planned source: {alias}")
    return target


def create_plan(repo: Path, source_arg: Path, destination_arg: str, alias_arg: Path, plan_path: Path) -> dict[str, Any]:
    source, destination, alias = resolve_paths(repo, source_arg, destination_arg, alias_arg)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"destination already exists: {destination}")
    alias_target = check_alias(alias, source)
    print(f"Inventory and hash source tree: {source}", flush=True)
    entries = collect_tree(source, show_progress=True)
    payload = {
        "version": 1,
        "repo": str(repo.resolve(strict=True)),
        "source": str(source),
        "destination": str(destination),
        "alias": str(alias),
        "alias_target": alias_target,
        "created_at": time.time(),
        "entries": entries,
    }
    atomic_json(plan_path, payload)
    total_bytes = sum(entry["size"] for entry in entries if entry["kind"] == "file")
    files = sum(entry["kind"] == "file" for entry in entries)
    directories = sum(entry["kind"] == "directory" for entry in entries)
    links = sum(entry["kind"] == "symlink" for entry in entries)
    print(f"Planned {files} files ({total_bytes} bytes), {directories} directories, {links} symlinks")
    print(f"Source: {source}\nDestination: {destination}\nAlias to retire after verification: {alias} -> {alias_target}")
    print(f"Plan: {plan_path}")
    return payload


def load_plan(repo: Path, plan_path: Path) -> dict[str, Any]:
    with plan_path.open("r", encoding="utf-8") as source:
        plan = json.load(source)
    if plan.get("version") != 1 or plan.get("repo") != str(repo.resolve(strict=True)):
        raise ValueError("plan version or checkout does not match")
    if not isinstance(plan.get("entries"), list) or not plan["entries"]:
        raise ValueError("plan has no tree entries")
    return plan


def planned_identity(item: dict[str, Any]) -> tuple[Any, ...]:
    return (item["path"], item["kind"], item["mode"], item["size"], item.get("sha256"), item.get("target"))


def ensure_partial_is_subset(destination: Path, planned: list[dict[str, Any]]) -> None:
    if not destination.exists() and not destination.is_symlink():
        return
    if destination.is_symlink():
        raise ValueError(f"destination root is a symlink; refusing: {destination}")
    actual = collect_tree(destination)
    expected_by_path = {item["path"]: item for item in planned}
    for item in actual:
        expected = expected_by_path.get(item["path"])
        if expected is None or planned_identity(item) != planned_identity(expected):
            raise ValueError(f"unplanned or changed destination entry; preserve it and inspect: {destination / item['path']}")


def copy_one_file(source: Path, destination: Path, planned: dict[str, Any]) -> None:
    source_stat = source.lstat()
    if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_size != planned["size"]:
        raise ValueError(f"source type or size changed since plan: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    digest = hashlib.sha256()
    size = 0
    try:
        with source.open("rb") as input_file, os.fdopen(fd, "wb") as output_file:
            while True:
                block = input_file.read(CHUNK_SIZE)
                if not block:
                    break
                output_file.write(block)
                digest.update(block)
                size += len(block)
            output_file.flush()
            os.fsync(output_file.fileno())
        if size != planned["size"] or digest.hexdigest() != planned["sha256"]:
            raise ValueError(f"source content changed since plan: {source}")
        os.chmod(temporary, planned["mode"])
        os.utime(temporary, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"destination appeared during copy: {destination}")
        os.link(temporary, destination)
        os.unlink(temporary)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def copy_plan(repo: Path, plan: dict[str, Any]) -> None:
    destination = Path(plan["destination"])
    source = Path(plan["source"])
    ensure_partial_is_subset(destination, plan["entries"])
    destination.mkdir(parents=True, exist_ok=True)
    copied = 0
    total = sum(item["size"] for item in plan["entries"] if item["kind"] == "file")
    complete_bytes = sum(
        item["size"] for item in collect_tree(destination) if item["kind"] == "file"
    ) if any(destination.iterdir()) else 0
    for item in plan["entries"]:
        target = destination / item["path"]
        origin = source / item["path"]
        if item["kind"] == "directory":
            if target.exists() and not target.is_dir():
                raise FileExistsError(f"destination type mismatch: {target}")
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, item["mode"])
        elif item["kind"] == "symlink":
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                if os.readlink(target) != item["target"]:
                    raise ValueError(f"destination symlink changed: {target}")
            elif target.exists():
                raise FileExistsError(f"destination type mismatch: {target}")
            else:
                os.symlink(item["target"], target)
        else:
            if target.is_file() and not target.is_symlink():
                if target.stat().st_size != item["size"] or sha256_file(target) != item["sha256"]:
                    raise ValueError(f"existing partial file differs from plan: {target}")
            else:
                copy_one_file(origin, target, item)
                copied += item["size"]
                complete_bytes += item["size"]
                if complete_bytes >= total or complete_bytes % PROGRESS_BYTES < item["size"]:
                    print(f"copied {complete_bytes}/{total} bytes; new in this run {copied}", flush=True)
    for item in reversed(plan["entries"]):
        if item["kind"] == "directory":
            directory = destination / item["path"]
            try:
                os.utime(directory, ns=(directory.stat().st_atime_ns, (source / item["path"]).stat().st_mtime_ns))
            except FileNotFoundError:
                raise ValueError(f"source directory disappeared: {source / item['path']}")
    print(f"copy stage complete; copied {copied} new bytes (tree total {total})")


def verify_copy(plan: dict[str, Any]) -> None:
    source = Path(plan["source"])
    destination = Path(plan["destination"])
    print("Verifying source and destination inventories and hashes", flush=True)
    expected = [planned_identity(item) for item in plan["entries"]]
    source_items = [planned_identity(item) for item in collect_tree(source, show_progress=True)]
    destination_items = [planned_identity(item) for item in collect_tree(destination, show_progress=True)]
    if source_items != expected:
        raise ValueError("source tree changed since the relocation plan")
    if destination_items != expected:
        raise ValueError("destination tree does not match the relocation plan")
    check_alias(Path(plan["alias"]), source, plan["alias_target"])
    print(f"verified {len(expected)} entries; all file sizes, hashes, modes, and symlinks match")


def retire_sources(plan: dict[str, Any]) -> None:
    source = Path(plan["source"])
    destination = Path(plan["destination"])
    alias = Path(plan["alias"])
    if destination.is_dir() and not destination.is_symlink():
        destination_items = [planned_identity(item) for item in collect_tree(destination, show_progress=True)]
        if destination_items != [planned_identity(item) for item in plan["entries"]]:
            raise ValueError("destination changed; source retained")
    else:
        raise ValueError(f"verified destination missing; source retained: {destination}")

    if alias.exists() or alias.is_symlink():
        check_alias(alias, source, plan["alias_target"])
    elif source.exists():
        raise ValueError(f"expected alias is missing; source retained: {alias}")

    if source.exists():
        expected_by_path = {item["path"]: item for item in plan["entries"]}
        for relative in sorted(expected_by_path, key=lambda value: (value.count("/"), value), reverse=True):
            item = expected_by_path[relative]
            path = source / relative
            if not path.exists() and not path.is_symlink():
                continue
            info = path.lstat()
            if item["kind"] == "file":
                if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != item["mode"] or info.st_size != item["size"] or sha256_file(path) != item["sha256"]:
                    raise ValueError(f"source changed; retained: {path}")
                path.unlink()
            elif item["kind"] == "symlink":
                if not stat.S_ISLNK(info.st_mode) or os.readlink(path) != item["target"]:
                    raise ValueError(f"source symlink changed; retained: {path}")
                path.unlink()
            else:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError(f"source directory changed; retained: {path}")
                path.rmdir()
        source.rmdir()
    if alias.exists() or alias.is_symlink():
        check_alias(alias, source, plan["alias_target"])
        alias.unlink()
    print(f"retired source tree {source} and stale alias {alias}")


def verify_retired(plan: dict[str, Any]) -> None:
    source = Path(plan["source"])
    destination = Path(plan["destination"])
    alias = Path(plan["alias"])
    if source.exists() or source.is_symlink():
        raise ValueError(f"legacy source still exists: {source}")
    if alias.exists() or alias.is_symlink():
        raise ValueError(f"stale alias still exists: {alias}")
    actual = [planned_identity(item) for item in collect_tree(destination, show_progress=True)]
    expected = [planned_identity(item) for item in plan["entries"]]
    if actual != expected:
        raise ValueError("destination changed after source retirement")
    print(f"verified relocation complete: {len(expected)} entries remain at {destination}")


def main() -> int:
    repo_default = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("plan", "copy", "verify-copy", "retire", "verify"))
    parser.add_argument("--repo", type=Path, default=repo_default)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--destination", default=DEFAULT_DESTINATION.as_posix())
    parser.add_argument("--alias", type=Path, default=DEFAULT_ALIAS)
    parser.add_argument("--plan", type=Path, default=DEFAULT_PLAN)
    args = parser.parse_args()
    repo = args.repo.resolve(strict=True)
    plan_path = args.plan if args.plan.is_absolute() else repo / args.plan
    try:
        if args.action == "plan":
            create_plan(repo, args.source, args.destination, args.alias, plan_path)
        else:
            plan = load_plan(repo, plan_path)
            if args.action == "copy":
                copy_plan(repo, plan)
            elif args.action == "verify-copy":
                verify_copy(plan)
            elif args.action == "retire":
                retire_sources(plan)
                verify_retired(plan)
            else:
                verify_retired(plan)
    except (OSError, ValueError, FileExistsError, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

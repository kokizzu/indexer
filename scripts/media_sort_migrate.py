#!/usr/bin/env python3
"""Hash-verified migration of legacy media-sort files into the Indexer repo."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEGACY_SORT_FILES = (
    (".tools/sort_finished_qbt_current.py", "scripts/media-sort/sort_finished_qbt_current.py"),
    (".tools/media_integrity_gate.py", "scripts/media-sort/media_integrity_gate.py"),
    (".tools/media_library_roots.py", "scripts/media-sort/media_library_roots.py"),
    (".tools/test_sort_finished_qbt_current.py", "scripts/media-sort/test_sort_finished_qbt_current.py"),
    ("scripts/canonicalize_sort_finished_qbt_plan.py", "scripts/media-sort/canonicalize_sort_finished_qbt_plan.py"),
    (".tsv/asnew_title_alias_manual.tsv", "data/media-sort/asnew_title_alias_manual.tsv"),
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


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


def checked_destination(repo: Path, relative: str) -> Path:
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise ValueError(f"destination must stay inside repo: {relative}")
    destination = repo / relative_path
    resolved = destination.resolve(strict=False)
    if not resolved.is_relative_to(repo):
        raise ValueError(f"destination escapes repo: {relative}")
    return resolved


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as source:
        value = json.load(source)
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def legacy_manifest(legacy_root: Path) -> dict[str, Any]:
    root = legacy_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"legacy root is not a directory: {root}")
    return {
        "version": 1,
        "items": [
            {"source": str(root / source), "destination": destination}
            for source, destination in LEGACY_SORT_FILES
        ],
    }


def create_plan(repo: Path, manifest_path: Path, plan_path: Path) -> dict[str, Any]:
    return create_plan_from_manifest(repo, read_json(manifest_path), plan_path)


def create_plan_from_manifest(repo: Path, manifest: dict[str, Any], plan_path: Path) -> dict[str, Any]:
    if manifest.get("version") != 1 or not isinstance(manifest.get("items"), list):
        raise ValueError("manifest must contain version=1 and an items array")

    items: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    seen_destinations: set[str] = set()
    for item in manifest["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("source"), str) or not isinstance(item.get("destination"), str):
            raise ValueError("each manifest item needs source and destination strings")
        source = Path(item["source"])
        if not source.is_absolute() or source.is_symlink() or not source.is_file():
            raise ValueError(f"source must be an existing regular file: {source}")
        destination = checked_destination(repo, item["destination"])
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"destination already exists: {destination}")
        source_key = str(source.resolve(strict=True))
        destination_key = str(destination)
        if source_key in seen_sources or destination_key in seen_destinations:
            raise ValueError("manifest contains a duplicate source or destination")
        seen_sources.add(source_key)
        seen_destinations.add(destination_key)
        items.append(
            {
                "source": source_key,
                "destination": str(destination.relative_to(repo)),
                "size": source.stat().st_size,
                "sha256": sha256_file(source),
            }
        )

    if not items:
        raise ValueError("refusing to create an empty migration plan")

    if plan_path.exists():
        previous = read_json(plan_path)
        verify_plan(repo, previous)

    plan = {
        "version": 1,
        "repo": str(repo),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "items": items,
    }
    atomic_json(plan_path, plan)
    return plan


def load_plan(repo: Path, plan_path: Path) -> dict[str, Any]:
    plan = read_json(plan_path)
    if plan.get("version") != 1 or plan.get("repo") != str(repo) or not isinstance(plan.get("items"), list):
        raise ValueError("plan version or repository does not match this checkout")
    return plan


def apply_plan(repo: Path, plan: dict[str, Any]) -> None:
    for item in plan["items"]:
        source = Path(item["source"])
        destination = checked_destination(repo, item["destination"])
        expected_hash = item["sha256"]
        expected_size = item["size"]

        if destination.exists() or destination.is_symlink():
            if not destination.is_file() or destination.is_symlink() or sha256_file(destination) != expected_hash:
                raise FileExistsError(f"destination collision or hash mismatch: {destination}")
            if source.exists():
                if source.is_symlink() or not source.is_file() or sha256_file(source) != expected_hash:
                    raise ValueError(f"source changed since plan: {source}")
                source.unlink()
            print(f"verified-existing {source} -> {destination} ({expected_size} bytes)")
            continue

        if source.is_symlink() or not source.is_file() or source.stat().st_size != expected_size or sha256_file(source) != expected_hash:
            raise ValueError(f"source changed since plan: {source}")

        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
        try:
            with source.open("rb") as input_file, os.fdopen(fd, "wb") as output_file:
                shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                output_file.flush()
                os.fsync(output_file.fileno())
            os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
            if Path(temporary).stat().st_size != expected_size or sha256_file(Path(temporary)) != expected_hash:
                raise IOError(f"staged copy did not verify: {destination}")
            os.link(temporary, destination)
            os.unlink(temporary)
            if destination.stat().st_size != expected_size or sha256_file(destination) != expected_hash:
                raise IOError(f"published destination did not verify: {destination}")
            if sha256_file(source) != expected_hash:
                raise ValueError(f"source changed during copy; source retained: {source}")
            source.unlink()
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
        print(f"moved {source} -> {destination} ({expected_size} bytes, sha256 {expected_hash})")


def copy_plan(repo: Path, plan: dict[str, Any]) -> None:
    """Copy planned files without retiring their rollback sources."""
    for item in plan["items"]:
        source = Path(item["source"])
        destination = checked_destination(repo, item["destination"])
        expected_hash = item["sha256"]
        expected_size = item["size"]
        if not source.is_file() or source.is_symlink() or source.stat().st_size != expected_size or sha256_file(source) != expected_hash:
            raise ValueError(f"source changed since plan: {source}")
        if destination.exists() or destination.is_symlink():
            if not destination.is_file() or destination.is_symlink() or destination.stat().st_size != expected_size or sha256_file(destination) != expected_hash:
                raise FileExistsError(f"destination collision or hash mismatch: {destination}")
            print(f"verified-copy-existing {source} -> {destination} ({expected_size} bytes)")
            continue

        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
        try:
            with source.open("rb") as input_file, os.fdopen(fd, "wb") as output_file:
                shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                output_file.flush()
                os.fsync(output_file.fileno())
            os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
            staged = Path(temporary)
            if staged.stat().st_size != expected_size or sha256_file(staged) != expected_hash:
                raise IOError(f"staged copy did not verify: {destination}")
            os.link(staged, destination)
            staged.unlink()
            if destination.stat().st_size != expected_size or sha256_file(destination) != expected_hash:
                raise IOError(f"published destination did not verify: {destination}")
            if source.stat().st_size != expected_size or sha256_file(source) != expected_hash:
                raise ValueError(f"source changed during copy; source retained: {source}")
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
        print(f"copied {source} -> {destination} ({expected_size} bytes, sha256 {expected_hash})")


def verify_copy_plan(repo: Path, plan: dict[str, Any]) -> None:
    failures = []
    for item in plan["items"]:
        source = Path(item["source"])
        destination = checked_destination(repo, item["destination"])
        expected_hash = item["sha256"]
        expected_size = item["size"]
        for label, path in (("source", source), ("destination", destination)):
            if not path.is_file() or path.is_symlink():
                failures.append(f"{label} missing or not regular: {path}")
                continue
            if path.stat().st_size != expected_size or sha256_file(path) != expected_hash:
                failures.append(f"{label} hash or size mismatch: {path}")
    if failures:
        raise ValueError("copy verification failed:\n" + "\n".join(failures))
    print(f"verified {len(plan['items'])} copied files; source and destination hashes match")


def retire_sources(repo: Path, plan: dict[str, Any]) -> None:
    """Remove only source files whose destination bytes still match the frozen plan."""
    for item in plan["items"]:
        source = Path(item["source"])
        destination = checked_destination(repo, item["destination"])
        expected_hash = item["sha256"]
        expected_size = item["size"]
        if not destination.is_file() or destination.is_symlink() or destination.stat().st_size != expected_size or sha256_file(destination) != expected_hash:
            raise ValueError(f"destination hash or size mismatch; source retained: {destination}")
        if not source.exists() and not source.is_symlink():
            print(f"already-retired {source}")
            continue
        if not source.is_file() or source.is_symlink() or source.stat().st_size != expected_size or sha256_file(source) != expected_hash:
            raise ValueError(f"source changed since plan; source retained: {source}")
        source.unlink()
        print(f"retired {source} after verifying {destination} ({expected_size} bytes, sha256 {expected_hash})")


def verify_plan(repo: Path, plan: dict[str, Any]) -> None:
    failures = []
    for item in plan["items"]:
        source = Path(item["source"])
        destination = checked_destination(repo, item["destination"])
        if source.exists() or source.is_symlink():
            failures.append(f"source still exists: {source}")
        if not destination.is_file() or destination.is_symlink():
            failures.append(f"destination missing or not regular: {destination}")
            continue
        if destination.stat().st_size != item["size"] or sha256_file(destination) != item["sha256"]:
            failures.append(f"destination hash or size mismatch: {destination}")
    if failures:
        raise ValueError("migration verification failed:\n" + "\n".join(failures))
    print(f"verified {len(plan['items'])} migrated files; all sources absent and destination hashes match")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("plan", "copy", "verify-copy", "retire", "apply", "verify"))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--legacy-root", type=Path)
    parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    repo = args.repo.resolve(strict=True)
    plan_path = args.plan if args.plan.is_absolute() else repo / args.plan

    try:
        if args.action == "plan":
            if (args.manifest is None) == (args.legacy_root is None):
                parser.error("plan requires exactly one of --manifest or --legacy-root")
            if args.manifest is not None:
                manifest_path = args.manifest if args.manifest.is_absolute() else repo / args.manifest
                manifest = read_json(manifest_path)
            else:
                legacy_root = args.legacy_root if args.legacy_root.is_absolute() else repo / args.legacy_root
                manifest = legacy_manifest(legacy_root)
            plan = create_plan_from_manifest(repo, manifest, plan_path)
            for item in plan["items"]:
                destination = checked_destination(repo, item["destination"])
                print(f"planned {item['source']} -> {destination} ({item['size']} bytes, sha256 {item['sha256']})")
            print(f"plan saved: {plan_path}")
        elif args.action == "copy":
            copy_plan(repo, load_plan(repo, plan_path))
        elif args.action == "verify-copy":
            verify_copy_plan(repo, load_plan(repo, plan_path))
        elif args.action == "retire":
            plan = load_plan(repo, plan_path)
            retire_sources(repo, plan)
            verify_plan(repo, plan)
        elif args.action == "apply":
            plan = load_plan(repo, plan_path)
            apply_plan(repo, plan)
        else:
            verify_plan(repo, load_plan(repo, plan_path))
    except (OSError, ValueError, FileExistsError, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

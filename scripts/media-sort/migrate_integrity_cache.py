#!/usr/bin/env python3
"""Move verified media integrity receipts and retire the legacy cache safely."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any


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
            json.dump(payload, output, sort_keys=True, separators=(",", ":"))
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


def regular_files(root: Path, pattern: str) -> list[Path]:
    files = []
    for path in sorted(root.glob(pattern)):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"cache entry is not a regular file: {path}")
        files.append(path)
    return files


def file_record(path: Path, root: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "relative": str(path.relative_to(root)),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": sha256_file(path),
    }


def resolve_receipt_log(raw: str, source_root: Path) -> Path:
    log = Path(raw)
    if not log.is_absolute():
        log = source_root.parents[2] / log
    return log.resolve(strict=True)


def receipt_failure_reason(raw: str, digest: str, size: int, source_root: Path) -> str | None:
    try:
        receipt = json.loads(raw)
        if receipt.get("sha256") != digest:
            return "hash mismatch"
        if receipt.get("size") != size:
            return "size mismatch"
        if type(receipt.get("decode_exit")) is not int or receipt["decode_exit"] != 0:
            return "decode failed"
        if not any(stream.get("codec_type") == "video" for stream in receipt["probe"]["streams"]):
            return "video stream missing"
        log = Path(receipt["decode_log"])
        candidate_log = log if log.is_absolute() else source_root.parents[2] / log
        resolved_log = resolve_receipt_log(str(log), source_root)
        if not resolved_log.is_relative_to(source_root):
            return "log outside cache root"
        if not candidate_log.is_file() or candidate_log.is_symlink():
            return "log missing or symlinked"
        if resolved_log.read_bytes().strip():
            return "log contains diagnostics"
        return None
    except json.JSONDecodeError:
        return "invalid receipt JSON"
    except (ValueError, KeyError, TypeError, OSError):
        return "receipt or log metadata invalid"


def receipt_is_valid(raw: str, digest: str, size: int, source_root: Path) -> bool:
    return receipt_failure_reason(raw, digest, size, source_root) is None


def open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=60)


def cacheable_rows(database: Path, source_root: Path) -> list[tuple[str, int, str]]:
    with open_readonly(database) as connection:
        rows = connection.execute("SELECT hash,size,result FROM receipts ORDER BY hash").fetchall()
    return [
        (digest, size, result)
        for digest, size, result in rows
        if receipt_is_valid(result, digest, size, source_root)
    ]


def make_plan(repo: Path, source_root: Path, target_root: Path, plan_path: Path) -> dict[str, Any]:
    source_root = source_root.resolve(strict=True)
    target_root = target_root if target_root.is_absolute() else repo / target_root
    target_root = target_root.resolve(strict=False)
    if not target_root.is_relative_to(repo):
        raise ValueError(f"cache destination must stay inside Indexer: {target_root}")
    database = source_root / "receipts.sqlite"
    if database.is_symlink() or not database.is_file():
        raise ValueError(f"legacy receipt database is missing or not regular: {database}")
    logs = regular_files(source_root, "*.log")
    progress = regular_files(source_root, "*.progress*")
    rows = cacheable_rows(database, source_root)
    failure_counts = Counter(
        reason
        for digest, size, raw in sqlite_rows(database)
        if (reason := receipt_failure_reason(raw, digest, size, source_root)) is not None
    )
    previous: dict[str, Any] = {}
    if plan_path.is_file():
        try:
            with plan_path.open("r", encoding="utf-8") as existing:
                prior = json.load(existing)
            if prior.get("version") == 1 and prior.get("source_root") == str(source_root) and prior.get("target_root") == str(target_root):
                previous = prior
        except (OSError, json.JSONDecodeError):
            previous = {}

    def records_for(paths: list[Path], key: str) -> list[dict[str, Any]]:
        old = {record["relative"]: record for record in previous.get(key, [])}
        records = []
        for path in paths:
            stat = path.stat()
            prior = old.get(str(path.relative_to(source_root)))
            if prior and prior.get("size") == stat.st_size and prior.get("mtime_ns") == stat.st_mtime_ns:
                records.append(prior)
            else:
                records.append(file_record(path, source_root))
        return records

    prior_db = previous.get("database", {})
    db_stat = database.stat()
    database_record = (
        prior_db
        if prior_db.get("size") == db_stat.st_size and prior_db.get("mtime_ns") == db_stat.st_mtime_ns
        else file_record(database, source_root)
    )
    plan = {
        "version": 1,
        "repo": str(repo),
        "source_root": str(source_root),
        "target_root": str(target_root),
        "database": database_record,
        "logs": records_for(logs, "logs"),
        "stale_progress": records_for(progress, "stale_progress"),
        "source_row_count": len(sqlite_rows(database)),
        "cacheable_row_count": len(rows),
        "receipt_failures": dict(failure_counts),
    }
    if (target_root / "receipts.sqlite").exists():
        raise FileExistsError(f"destination receipt database already exists: {target_root / 'receipts.sqlite'}")
    for record in plan["logs"]:
        destination = target_root / record["relative"]
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"destination log already exists: {destination}")
    atomic_json(plan_path, plan)
    return plan


def sqlite_rows(database: Path) -> list[tuple[str, int, str]]:
    with open_readonly(database) as connection:
        return connection.execute("SELECT hash,size,result FROM receipts ORDER BY hash").fetchall()


def load_plan(repo: Path, path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as source:
        plan = json.load(source)
    if plan.get("version") != 1 or plan.get("repo") != str(repo):
        raise ValueError("cache migration plan does not match this Indexer checkout")
    source_root = Path(plan["source_root"])
    target_root = Path(plan["target_root"])
    if not target_root.is_relative_to(repo):
        raise ValueError(f"planned destination escapes Indexer: {target_root}")
    if not source_root.is_absolute() or not isinstance(plan.get("logs"), list) or not isinstance(plan.get("stale_progress"), list):
        raise ValueError("invalid cache migration plan")
    return plan


def verify_source_record(root: Path, record: dict[str, Any], *, verify_hash: bool = True) -> Path:
    path = root / record["relative"]
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"planned cache file is missing or not regular: {path}")
    stat = path.stat()
    if stat.st_size != record["size"] or stat.st_mtime_ns != record["mtime_ns"] or (verify_hash and sha256_file(path) != record["sha256"]):
        raise ValueError(f"planned cache file changed since inventory: {path}")
    return path


def copy_file(source: Path, destination: Path, expected: dict[str, Any]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_file() or destination.stat().st_size != expected["size"] or sha256_file(destination) != expected["sha256"]:
            raise FileExistsError(f"destination collision or hash mismatch: {destination}")
        return
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with source.open("rb") as input_file, os.fdopen(fd, "wb") as output_file:
            shutil.copyfileobj(input_file, output_file, 1024 * 1024)
            output_file.flush()
            os.fsync(output_file.fileno())
        staged = Path(temporary)
        if staged.stat().st_size != expected["size"] or sha256_file(staged) != expected["sha256"]:
            raise IOError(f"staged cache file failed verification: {destination}")
        os.link(staged, destination)
        staged.unlink()
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def copy_database(plan: dict[str, Any]) -> None:
    source_root = Path(plan["source_root"])
    target_root = Path(plan["target_root"])
    source = source_root / "receipts.sqlite"
    destination = target_root / "receipts.sqlite"
    if destination.exists() or destination.is_symlink():
        verify_destination(plan)
        return
    temporary = target_root / f".receipts.sqlite.{os.getpid()}.tmp"
    target_root.mkdir(parents=True, exist_ok=True)
    try:
        source_db = open_readonly(source)
        target_db = sqlite3.connect(temporary)
        try:
            source_db.backup(target_db)
            rows = target_db.execute("SELECT hash,size,result FROM receipts ORDER BY hash").fetchall()
            log_names = {record["relative"] for record in plan["logs"]}
            for digest, size, raw in rows:
                if not receipt_is_valid(raw, digest, size, source_root):
                    target_db.execute("DELETE FROM receipts WHERE hash=?", (digest,))
                    continue
                receipt = json.loads(raw)
                relative = str(resolve_receipt_log(receipt["decode_log"], source_root).relative_to(source_root))
                if relative not in log_names:
                    target_db.execute("DELETE FROM receipts WHERE hash=?", (digest,))
                    continue
                receipt["decode_log"] = str(target_root / relative)
                target_db.execute(
                    "UPDATE receipts SET result=? WHERE hash=?",
                    (json.dumps(receipt, separators=(",", ":")), digest),
                )
            target_db.commit()
            target_db.execute("PRAGMA journal_mode=DELETE")
            target_db.execute("VACUUM")
            check = target_db.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise IOError(f"copied receipt database integrity check failed: {check}")
        finally:
            target_db.close()
            source_db.close()
        os.link(temporary, destination)
        temporary.unlink()
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def verify_destination(plan: dict[str, Any]) -> None:
    source_root = Path(plan["source_root"])
    target_root = Path(plan["target_root"])
    database = target_root / "receipts.sqlite"
    if not database.is_file() or database.is_symlink():
        raise ValueError(f"migrated receipt database is missing: {database}")
    with open_readonly(database) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        count = connection.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
        if not integrity or integrity[0] != "ok":
            raise ValueError(f"migrated receipt database integrity check failed: {integrity}")
    if count != plan["cacheable_row_count"]:
        raise ValueError(f"migrated cacheable receipt count changed: expected {plan['cacheable_row_count']}, got {count}")
    for record in plan["logs"]:
        destination = target_root / record["relative"]
        if destination.is_symlink() or not destination.is_file() or destination.stat().st_size != record["size"] or sha256_file(destination) != record["sha256"]:
            raise ValueError(f"migrated decode log failed verification: {destination}")
    for digest, size, raw in sqlite_rows(database):
        receipt = json.loads(raw)
        log = Path(receipt["decode_log"])
        if not log.is_relative_to(target_root) or not log.is_file() or log.is_symlink() or log.read_bytes().strip():
            raise ValueError(f"migrated successful receipt has no empty verified log: {digest}")
        if receipt.get("sha256") != digest or receipt.get("size") != size or receipt.get("decode_exit") != 0:
            raise ValueError(f"migrated receipt metadata mismatch: {digest}")


def verify_full_plan(plan: dict[str, Any]) -> None:
    source_root = Path(plan["source_root"])
    verify_source_record(source_root, plan["database"])
    for record in plan["logs"]:
        verify_source_record(source_root, record)
    for record in plan["stale_progress"]:
        verify_source_record(source_root, record, verify_hash=False)
    if len(sqlite_rows(source_root / "receipts.sqlite")) != plan["source_row_count"]:
        raise ValueError("legacy receipt row count changed since inventory")
    expected = []
    log_names = {record["relative"] for record in plan["logs"]}
    for digest, size, raw in sqlite_rows(source_root / "receipts.sqlite"):
        if not receipt_is_valid(raw, digest, size, source_root):
            continue
        receipt = json.loads(raw)
        relative = str(resolve_receipt_log(receipt["decode_log"], source_root).relative_to(source_root))
        if relative not in log_names:
            continue
        receipt["decode_log"] = str(Path(plan["target_root"]) / relative)
        expected.append((digest, size, json.dumps(receipt, separators=(",", ":"))))
    if expected != sqlite_rows(Path(plan["target_root"]) / "receipts.sqlite"):
        raise ValueError("migrated receipts differ from the frozen successful source receipts")
    verify_destination(plan)


def copy_cache(plan: dict[str, Any]) -> None:
    source_root = Path(plan["source_root"])
    for record in [plan["database"], *plan["logs"], *plan["stale_progress"]]:
        verify_source_record(source_root, record, verify_hash=record not in plan["stale_progress"])
    for record in plan["logs"]:
        source_file = source_root / record["relative"]
        copy_file(source_file, Path(plan["target_root"]) / record["relative"], record)
    copy_database(plan)
    verify_full_plan(plan)


def ensure_no_decoder() -> None:
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            arguments = [part.decode(errors="ignore") for part in (entry / "cmdline").read_bytes().split(b"\0") if part]
        except OSError:
            continue
        executable = Path(arguments[0]).name.lower() if arguments else ""
        if executable == "ffmpeg" or any(
            argument.endswith(("sort_finished_qbt_current.py", "media_integrity_gate.py"))
            for argument in arguments[1:]
        ):
            raise RuntimeError(f"active media verification process prevents cache retirement: pid {entry.name}")


def retire_sources(plan: dict[str, Any]) -> None:
    verify_destination(plan)
    ensure_no_decoder()
    source_root = Path(plan["source_root"])
    records = [plan["database"], *plan["logs"], *plan["stale_progress"]]
    for record in records:
        source = source_root / record["relative"]
        if not source.exists() and not source.is_symlink():
            continue
        verify_source_record(source_root, record, verify_hash=record not in plan["stale_progress"])
        source.unlink()
        print(f"retired {source} ({record['size']} bytes, sha256 {record['sha256']})")
    remaining = [source_root / record["relative"] for record in records if (source_root / record["relative"]).exists()]
    if remaining:
        raise ValueError("legacy cache retirement incomplete: " + ", ".join(map(str, remaining[:10])))
    verify_destination(plan)
    print("legacy receipt DB, decode logs, and frozen stale progress files retired")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("plan", "copy", "verify", "retire"))
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--source", type=Path, default=Path("state/media-sort/legacy-movie-ops/.tsv/library_playability/full_decode"))
    parser.add_argument("--target", type=Path, default=Path("state/media-sort/full_decode"))
    parser.add_argument("--plan", type=Path, default=Path("state/media-sort/integrity-cache-migration.json"))
    args = parser.parse_args()
    repo = args.repo.resolve(strict=True)
    source = args.source if args.source.is_absolute() else repo / args.source
    target = args.target if args.target.is_absolute() else repo / args.target
    plan_path = args.plan if args.plan.is_absolute() else repo / args.plan
    try:
        if args.action == "plan":
            plan = make_plan(repo, source, target, plan_path)
            progress_bytes = sum(record["size"] for record in plan["stale_progress"])
            log_bytes = sum(record["size"] for record in plan["logs"])
            print(f"planned {plan['cacheable_row_count']}/{plan['source_row_count']} reusable receipts")
            for reason, count in Counter(plan["receipt_failures"]).most_common(5):
                print(f"receipt hold: {reason} ({count})")
            print(f"planned {len(plan['logs'])} logs ({log_bytes} bytes) and {len(plan['stale_progress'])} stale progress files ({progress_bytes} bytes)")
            print(f"planned database {plan['database']['size']} bytes; destination {plan['target_root']}")
            print(f"plan saved: {plan_path}")
        else:
            plan = load_plan(repo, plan_path)
            if args.action == "copy":
                copy_cache(plan)
                print("copied and verified migrated receipts; source retained")
            elif args.action == "verify":
                verify_full_plan(plan)
                print("source and Indexer cache verified; all frozen hashes and receipts match")
            else:
                retire_sources(plan)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

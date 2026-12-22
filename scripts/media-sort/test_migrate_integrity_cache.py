import json
import sqlite3
import tempfile
from pathlib import Path

from migrate_integrity_cache import copy_cache, make_plan, retire_sources, verify_full_plan


def main():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repo = root / "indexer"
        source_root = root / "legacy" / ".tsv" / "library_playability" / "full_decode"
        target_root = repo / "state" / "media-sort" / "full_decode"
        repo.mkdir()
        source_root.mkdir(parents=True)
        legacy_alias = root / "movie-ops"
        legacy_alias.symlink_to(root / "legacy", target_is_directory=True)
        log = source_root / ("a" * 64 + ".log")
        log.write_bytes(b"")
        progress = source_root / ("a" * 64 + ".progress")
        progress.write_text("progress=end\n", encoding="utf-8")
        database = source_root / "receipts.sqlite"
        digest = "a" * 64
        receipt = {
            "sha256": digest,
            "size": 123,
            "decode_exit": 0,
            "decode_log": ".tsv/library_playability/full_decode/" + log.name,
            "probe": {"streams": [{"codec_type": "video"}]},
        }
        alias_receipt = dict(receipt, sha256="c" * 64, size=124, decode_log=str(legacy_alias / ".tsv" / "library_playability" / "full_decode" / log.name))
        current_receipt = {
            "sha256": "d" * 64,
            "size": 125,
            "decode_exit": 0,
            "probe": {"streams": [{"codec_type": "video"}]},
        }
        invalid = dict(receipt, sha256="b" * 64, decode_exit=1, decode_log=str(source_root / "missing.log"))
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE receipts(hash TEXT PRIMARY KEY,size INTEGER,result TEXT)")
            connection.execute("INSERT INTO receipts VALUES (?,?,?)", (digest, 123, json.dumps(receipt)))
            connection.execute("INSERT INTO receipts VALUES (?,?,?)", ("c" * 64, 124, json.dumps(alias_receipt)))
            connection.execute("INSERT INTO receipts VALUES (?,?,?)", ("d" * 64, 125, json.dumps(current_receipt)))
            connection.execute("INSERT INTO receipts VALUES (?,?,?)", ("b" * 64, 456, json.dumps(invalid)))

        plan_path = repo / "state" / "media-sort" / "integrity-cache-migration.json"
        plan = make_plan(repo, source_root, target_root, plan_path)
        assert plan["source_row_count"] == 4
        assert plan["cacheable_row_count"] == 3, plan["receipt_failures"]
        copy_cache(plan)
        verify_full_plan(plan)
        assert database.is_file() and log.is_file() and progress.is_file()

        migrated = target_root / "receipts.sqlite"
        with sqlite3.connect(migrated) as connection:
            rows = connection.execute("SELECT hash,size,result FROM receipts").fetchall()
        assert len(rows) == 3 and {row[0] for row in rows} == {digest, "c" * 64, "d" * 64}
        migrated_receipt = json.loads(next(row[2] for row in rows if row[0] == digest))
        assert "decode_log" not in migrated_receipt

        retire_sources(plan)
        assert not database.exists() and log.is_file() and not progress.exists()
        assert migrated.is_file()

    print("PASS exact cache copy, successful-receipt filter, rebasing, verification, resumable retirement")


if __name__ == "__main__":
    main()

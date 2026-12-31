#!/usr/bin/env python3
"""Report unresolved Media Ops rows without opening the database for writes."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import zlib
from urllib.parse import quote


UNRESOLVED_STATES = ("pending", "running", "held", "failed")


def report(database_path: Path, run: str = "", titles: str = "", state: str = "",
           *, priorities: bool = False) -> dict[str, object]:
    decode_scope = ("i.run_id=? AND (r.queue_name='integrity-check' OR "
                    "(r.task='arrival-decode' AND r.queue_name GLOB 'arrival-check-*'))")
    condition = "i.state IN (?, ?, ?, ?)"
    params = UNRESOLVED_STATES
    if priorities:
        if not run.strip() or state or titles:
            raise ValueError("priority snapshot requires only the integrity run")
        condition = """i.run_id=? AND r.queue_name='integrity-check' AND r.task='full-video-decode'
            AND i.item_id IN (SELECT item_id FROM media_ops_integrity_priority WHERE run_id=?)"""
        params = (run, run)
    elif state:
        if not run.strip() or titles or state not in UNRESOLVED_STATES:
            raise ValueError("provide one unresolved state and an integrity run without title fragments")
        condition = decode_scope + " AND i.state=?"
        params = (run, state)
    elif run or titles:
        terms = tuple(term.strip() for term in titles.split("|") if term.strip())
        if not run.strip() or not 1 <= len(terms) <= 32:
            raise ValueError("provide an integrity run and 1-32 pipe-separated title fragments")
        condition = decode_scope + " AND (" + " OR ".join(
            "instr(lower(i.source_path), lower(?)) > 0" for _ in terms
        ) + ")"
        params = (run, *terms)
    database = database_path.resolve(strict=True)
    uri = f"file:{quote(str(database), safe='/')}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(f"""
            SELECT r.id AS run_id, r.task, r.queue_name, r.status AS run_status,
                   r.updated_at AS run_updated_at, i.item_id, i.title, i.state,
                   i.source_path, i.destination_path, i.destination_scope,
                   i.category, i.size_bytes, i.reason, i.error, i.updated_at
            FROM media_ops_items AS i
            JOIN media_ops_runs AS r ON r.id = i.run_id
            WHERE {condition}
            ORDER BY CASE i.state
                         WHEN 'running' THEN 0
                         WHEN 'pending' THEN 1
                         WHEN 'failed' THEN 2
                         WHEN 'held' THEN 3
                         ELSE 4
                     END,
                     r.updated_at DESC, i.run_id, {"i.size_bytes," if priorities else ""} i.item_id
            {"LIMIT 2001" if run else ""}
        """, params).fetchall()
        if run and len(rows) > 2000:
            raise ValueError("more than 2000 matches; narrow the title fragments")

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    return {
        "counts": {
            "items": len(rows),
            "by_state": dict(sorted(counts.items())),
            "runs": len({row["run_id"] for row in rows}),
        },
        "items": [dict(row) for row in rows],
    }


def diagnostic_hint(blob: bytes, size: int, digest: str) -> str:
    """Summarize trusted, bounded stderr without publishing raw filenames or logs."""
    if not 0 <= size <= 1024 * 1024:
        return "oversize"
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(blob, size + 1)
    except zlib.error:
        return "invalid"
    if not decoder.eof or len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        return "invalid"
    message = raw.lower()
    for token in (b"input/output error", b"invalid data", b"error while decoding",
                  b"corrupt", b"premature", b"non monotonically increasing",
                  b"non-monotonous", b"timestamp", b"invalid nal", b"missing picture"):
        if token in message:
            return token.decode()
    return "other"


def historical_decode(db: sqlite3.Connection, hashes: list, size: int) -> str:
    from media_integrity_gate import valid_cached_receipt

    if len(hashes) > 1:
        return "ambiguous"
    if hashes:
        digest = hashes[0][0]
        row = db.execute("SELECT result FROM receipts WHERE hash=? AND size=?", (digest, size)).fetchone()
        try:
            if row and valid_cached_receipt(row[0], digest, size):
                return "pass-needs-identity"
        except AttributeError:  # Malformed JSON structure, not a usable receipt.
            pass
    return "no-pass"


def annotate_receipts(database: Path, items: list[dict], *, pending: bool, by_size: bool = False) -> None:
    """Historical hints only: never issue a playback verdict from path and size."""
    with sqlite3.connect(database.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        missing = {}
        for item in items:
            if pending and item["state"] != "pending":
                continue
            hashes = db.execute("""
                SELECT DISTINCT sha256 FROM file_receipt_identities
                WHERE path=? AND size=? LIMIT 2
            """, (item["source_path"], item["size_bytes"])).fetchall()
            item["historical_decode"] = historical_decode(db, hashes, item["size_bytes"])
            if pending:
                path = Path(item["source_path"])
                if not hashes and len(path.stem) >= 10:
                    missing.setdefault((path.name, item["size_bytes"]), []).append(item)
            elif len(hashes) > 1:
                item["historical_diagnostics"] = ["ambiguous"]
            elif hashes:
                item["historical_diagnostics"] = [
                    f"{stage}:{code}:{diagnostic_hint(blob, size, digest)}"
                    for stage, code, blob, size, digest in db.execute(
                        """SELECT stage, exit_code, substr(content_zlib,1,1050000), uncompressed_bytes, sha256
                           FROM decode_diagnostics WHERE hash=? ORDER BY stage""",
                        hashes[0],
                    )
                ]
            else:
                item["historical_diagnostics"] = []

        if not missing:
            return
        # One size-filtered scan for moved files. A basename is never proof of identity.
        sizes = sorted({size for _, size in missing})
        candidates = {}
        for path, size, digest in db.execute("""
            SELECT path, size, sha256 FROM file_receipt_identities
            WHERE size IN (SELECT value FROM json_each(?))
        """, (json.dumps(sizes),)):
            key = (os.path.basename(path), size)
            if key in missing:
                hashes = candidates.setdefault(key, set())
                if len(hashes) < 2:
                    hashes.add((digest,))
        for key, hashes in candidates.items():
            hint = historical_decode(db, list(hashes), key[1])
            for item in missing[key]:
                item["historical_decode"] = "moved-pass-needs-hash" if hint == "pass-needs-identity" else hint

        # Legacy receipts may predate file identities. Scan once, never per path.
        if by_size:
            unmatched = {}
            for rows in missing.values():
                for item in rows:
                    if item["historical_decode"] == "no-pass" and item["size_bytes"] > 0:
                        unmatched.setdefault(item["size_bytes"], []).append(item)
            if not unmatched:
                return
            for size, digest in db.execute("""
                SELECT size, min(hash) FROM receipts
                WHERE size IN (SELECT value FROM json_each(?))
                GROUP BY size HAVING count(*) = 1
            """, (json.dumps(list(unmatched)),)):
                if historical_decode(db, [(digest,)], size) == "pass-needs-identity":
                    for item in unmatched[size]:
                        item["historical_decode"] = "size-only-needs-hash"


def pending_move_candidates(database: Path, run: str) -> dict:
    """Find possible stale parents, not proof of current file identity."""
    with sqlite3.connect(database.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM media_ops_runs WHERE id=? AND queue_name='integrity-check'",
                          (run,)).fetchone():
            raise ValueError("expected an existing integrity-check run")
        moves = db.execute("""
            SELECT m.run_id,m.source_path,m.destination_path,m.created_at
            FROM media_ops_moves m JOIN media_ops_runs r ON r.id=m.run_id
            WHERE m.indexed=1 AND m.item_id='reconcile' AND m.run_id GLOB 'external-path-*'
              AND r.task='external-path-change' AND r.status='completed'
            ORDER BY m.created_at,m.run_id
        """).fetchall()
        parents = {move["source_path"]: [] for move in moves}
        pending = 0
        for item, path in db.execute("SELECT item_id,source_path FROM media_ops_items WHERE run_id=? AND state='pending'",
                                     (run,)):
            pending += 1
            ids = parents.get(path.rpartition("/")[0])
            if ids is not None:
                ids.append(item)
    outgoing = {}
    for move in moves:
        outgoing.setdefault(move["source_path"], []).append(move)
    matches = []
    for move in moves:
        source = move["source_path"]
        if not parents[source]:
            continue
        current = move
        seen = {source}
        successors = []
        ambiguous = len(outgoing[source]) != 1
        while not ambiguous and current["destination_path"] in outgoing:
            folder = current["destination_path"]
            choices = outgoing[folder]
            if folder in seen or len(choices) != 1 or choices[0]["created_at"] <= current["created_at"]:
                ambiguous = True
                break
            seen.add(folder)
            current = choices[0]
            successors.append(dict(current))
        matches.append(dict(move, item_ids=sorted(parents[source]), successors=successors, ambiguous=ambiguous))
    return dict(pending=pending, matches=matches)


def history(database_path: Path, filename: str) -> dict[str, object]:
    """Report recorded events, not inferred file disposition."""
    if not filename or filename in (".", "..") or Path(filename).name != filename:
        raise ValueError("expected one exact filename")
    suffix = "/" + filename
    uri = database_path.resolve(strict=True).as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT run_id, item_id, source_path, destination_path, created_at AS event_time,
                   'path-change' AS event, indexed
            FROM media_ops_path_changes
            WHERE substr(source_path, -length(:suffix))=:suffix OR substr(destination_path, -length(:suffix))=:suffix
            UNION ALL
            SELECT run_id, item_id, source_path, destination_path, updated_at, state, NULL
            FROM media_ops_items
            WHERE substr(source_path, -length(:suffix))=:suffix OR substr(destination_path, -length(:suffix))=:suffix
            ORDER BY event_time, run_id, item_id LIMIT 501
        """, {"suffix": suffix}).fetchall()
    return {"history": [dict(row) for row in rows[:500]], "truncated": len(rows) > 500}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: report_unresolved_mediaops.py DATABASE", file=sys.stderr)
        return 2
    try:
        filename = os.getenv("MEDIA_REVIEW_FILENAME")
        run = os.getenv("MEDIA_REVIEW_INTEGRITY_RUN", "")
        titles = os.getenv("MEDIA_REVIEW_TITLES", "")
        state = os.getenv("MEDIA_REVIEW_STATE", "")
        if filename is not None and (run or titles or state):
            raise ValueError("filename history cannot be combined with integrity filters")
        receipts = os.getenv("MEDIA_REVIEW_RECEIPTS")
        priorities = os.getenv("MEDIA_REVIEW_PRIORITIES") == "1"
        if priorities and (filename is not None or os.getenv("MEDIA_REVIEW_MOVES") == "1" or receipts is not None):
            raise ValueError("priority snapshot requires only the integrity run")
        if os.getenv("MEDIA_REVIEW_MOVES") == "1":
            if filename is not None or titles or state or receipts is not None:
                raise ValueError("move candidates require only the integrity run")
            print(json.dumps(pending_move_candidates(Path(argv[0]), run), ensure_ascii=False))
            return 0
        if receipts is not None and state != "failed" and not titles.strip():
            raise ValueError("receipt hints require MEDIA_REVIEW_STATE=failed or scoped titles")
        data = history(Path(argv[0]), filename) if filename is not None else report(
            Path(argv[0]), run, titles, state, priorities=priorities)
        if receipts is not None:
            annotate_receipts(Path(receipts), data["items"], pending=bool(titles),
                              by_size=os.getenv("MEDIA_REVIEW_LEGACY_SIZES") == "1")
        print(json.dumps(data, ensure_ascii=False, indent=2))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"read-only Media Ops report failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

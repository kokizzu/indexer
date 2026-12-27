"""Move a reviewed, detached single-film folder across mounts in two stages."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys

import media_integrity_gate as gate
from media_library_roots import WESTERN_MOVIE_ROOT
from media_mount_guard import PinnedPaths, preflight
from season_pair import consumers, digest, tree


def single(path):
    if path.parent.is_symlink() or set(path.parent.iterdir()) != {path}:
        raise ValueError("expected only the reviewed video")
    return tree(path.parent)


def transfer(source, dest, sha, action, key, recheck):
    roots = [p.parent.resolve(strict=False) for p in (source, dest)]
    left = single(source)
    right = single(dest) if os.path.lexists(dest.parent) else None
    blocked = consumers(roots)
    if blocked:
        raise ValueError(str(blocked))
    plan = dict(source=str(roots[0] / source.name), destination=str(roots[1] / dest.name),
                sha256=sha, before=left, after=right, action='retire' if right else 'copy')
    expected = digest(plan)
    recheck()
    if action == 'plan':
        print(json.dumps(dict(plan, review=expected)))
        return expected
    if key != expected or action != plan['action']:
        raise ValueError("unreviewed action or stale plan")
    if action == 'copy':
        dest.parent.mkdir()
        with source.open('rb') as reader, dest.open('xb') as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        right = single(dest)
    else:
        for path in (source, dest):
            with path.open('rb') as reader:
                if hashlib.file_digest(reader, 'sha256').hexdigest() != sha:
                    raise ValueError(f"hash mismatch at {path}; preserve both files")
    if consumers(roots) or left != single(source) or right != single(dest):
        raise ValueError("paths changed or busy; preserve both files")
    recheck()
    if action == 'retire':
        fd = os.open(source.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(fd).st_ino != left['.'][1] or single(source) != left:
                raise ValueError("staging folder changed")
            os.unlink(source.name, dir_fd=fd)
            if source.parent.lstat().st_ino == left['.'][1]:
                source.parent.rmdir()
        finally:
            os.close(fd)
    recheck()
    return right


def main(action):
    source = Path(os.environ['MEDIA_MOVIE_SOURCE'])
    year = re.search(r" ((?:19|20)\d\d) \[w\d+\]$", source.parent.name)
    if (source.parent.parent != Path('/media/kyz/Sea8TBG/Downloads/_w2sort')
            or not year or source.suffix.lower() not in ('.mkv', '.mp4')):
        raise ValueError("expected a single staged movie in a year-marked folder")
    dest = WESTERN_MOVIE_ROOT / ('_w' + year[1]) / source.parent.name / source.name
    write = action != 'plan'
    preflight([source, dest], write)
    with PinnedPaths([source, dest], write) as pins:
        src, dst = pins.resolve(source), pins.resolve(dest)
        if src.resolve(strict=True) != source or dst.resolve(strict=False) != dest:
            raise ValueError("unexpected alias")
        before = single(src)
        receipt = gate.inspect_cached_receipt(source)
        if not receipt['english_subtitle_streams']:
            raise ValueError("review English coverage first")

        def check():
            pins.recheck()
            if src.parent.exists() and single(src) != before:
                raise ValueError("source changed after receipt lookup")

        result = transfer(src, dst, receipt['sha256'], action, os.getenv('MEDIA_MOVIE_REVIEW'), check)
        if action == 'retire':
            info = dst.stat()
            if result != single(dst):
                raise ValueError("destination changed before receipt binding")
            with sqlite3.connect(gate.ROOT / 'receipts.sqlite', timeout=30) as db:
                gate.remember_file_identity(db, dest, info, receipt['sha256'])
        if write:
            print(json.dumps(dict(action=action, source=str(source), destination=str(dest),
                                  bytes=dst.stat().st_size, sha256=receipt['sha256'])))


if __name__ == '__main__':
    main(sys.argv[1])

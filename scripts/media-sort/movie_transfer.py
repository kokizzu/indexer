"""Move a detached film folder or one reviewed episode across mounts in two stages."""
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
from sort_finished_qbt_current import EASTERN_STAGING, WESTERN_FINAL


def single(path):
    if path.parent.is_symlink() or set(path.parent.iterdir()) != {path}:
        raise ValueError("expected only the reviewed video")
    return tree(path.parent)


def member(path):
    members = tree(path.parent)
    if not members[path.name][0]:
        raise ValueError("expected a nonempty episode file")
    return {name: members[name] for name in ('.', path.name)}


def check_open_files(paths):
    for fd in Path('/proc').glob('[0-9]*/fd/*'):
        try:
            name = os.readlink(fd)
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if name in paths:
            raise ValueError(f"open file: {name}")


def transfer(source, dest, sha, action, key, recheck, *, episode=False):
    roots = [p.parent.resolve(strict=False) for p in (source, dest)]
    inspect = member if episode else single
    watched = [roots[0] / source.name, roots[1]] if episode else roots
    left = inspect(source)
    right = inspect(dest) if os.path.lexists(dest if episode else dest.parent) else None
    blocked = consumers(watched)
    if blocked:
        raise ValueError(str(blocked))
    plan = dict(source=str(roots[0] / source.name), destination=str(roots[1] / dest.name),
                sha256=sha, before=left, after=right, action='retire' if right else 'copy')
    if episode:
        check_open_files({plan['source'], plan['destination']})
    expected = digest(plan)
    recheck()
    if action == 'plan':
        print(json.dumps(dict(plan, review=expected)))
        return expected
    if key != expected or action != plan['action']:
        raise ValueError("unreviewed action or stale plan")
    if action == 'copy':
        if not episode:
            dest.parent.mkdir()
        elif shutil.disk_usage(dest.parent).free < left[source.name][0]:
            raise ValueError("insufficient destination space")
        with source.open('rb') as reader, dest.open('xb') as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        right = inspect(dest)
    else:
        for path in (source, dest):
            with path.open('rb') as reader:
                if hashlib.file_digest(reader, 'sha256').hexdigest() != sha:
                    raise ValueError(f"hash mismatch at {path}; preserve both files")
    if consumers(watched) or left != inspect(source) or right != inspect(dest):
        raise ValueError("paths changed or busy; preserve both files")
    if episode:
        check_open_files({plan['source'], plan['destination']})
    recheck()
    if action == 'retire':
        fd = os.open(source.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(fd).st_ino != left['.'][1] or inspect(source) != left:
                raise ValueError("staging folder changed")
            recheck()
            os.unlink(source.name, dir_fd=fd)
            if not episode and source.parent.lstat().st_ino == left['.'][1]:
                source.parent.rmdir()
        finally:
            os.close(fd)
    recheck()
    return right


def episode_main(action):
    source = Path(os.environ['MEDIA_EPISODE_SOURCE'])
    folder = Path(os.environ['MEDIA_EPISODE_FOLDER'])
    episode = re.search(r'(?i)\b(S\d+)E\d+\b', source.name)
    if (source.parent.parent != WESTERN_FINAL.parent / '_ws2sort'
            or folder.parent != EASTERN_STAGING or source.suffix.lower() != '.mkv'
            or not episode or not all(re.search(r'(?i)\b' + episode[1] + r'\b', p.name)
                                      for p in (source.parent, folder))):
        raise ValueError("expected a season-matched staging episode")
    dest = folder / source.name
    with PinnedPaths([source, dest], write=action != 'plan') as pins:
        src, dst = pins.resolve(source), pins.resolve(dest)
        if src.resolve(strict=True) != source or dst.resolve(strict=False) != dest or not dst.parent.is_dir():
            raise ValueError("expected canonical paths and an existing destination folder")
        before = member(src)
        receipt = gate.inspect_content_receipt(src)
        if receipt['receipt_status'] != 'reusable_by_content_hash' or member(src) != before:
            raise ValueError("expected verified episode playback")
        result = transfer(src, dst, receipt['sha256'], action, os.getenv('MEDIA_EPISODE_REVIEW'),
                          pins.recheck, episode=True)
        if action == 'retire':
            info = dst.stat()
            if member(dst) != result:
                raise ValueError("destination changed before receipt binding")
            with sqlite3.connect(gate.ROOT / 'receipts.sqlite', timeout=30) as db:
                gate.remember_file_identity(db, dest, info, receipt['sha256'])
        if action != 'plan':
            print(json.dumps(dict(action=action, source=str(source), destination=str(dest),
                                  bytes=dst.stat().st_size, sha256=receipt['sha256'])))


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
    if sys.argv[1] == 'episode':
        episode_main(sys.argv[2])
    else:
        main(sys.argv[1])

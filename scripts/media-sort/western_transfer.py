"""Two-stage relocation of detached, flat Western season folders."""
import json
import os
from pathlib import Path
import re
import shutil
import sys
from contextlib import ExitStack

from media_mount_guard import PinnedPaths
from season_pair import apply, consumers, digest, inventory, tree
from western_merge_plan import ANIME_FINAL, WESTERN_FINAL, LANES, claim_paths, identity, related


def release_extras(folder):
    """Allow only known metadata left behind by detached single-episode releases."""
    if not re.search(r'(?i)\bS\d+E\d+\b', folder.name):
        return None
    members = tree(folder)
    if folder.name + '.nfo' not in members:
        return None
    for name, (size, *_) in members.items():
        if size is None:
            if name not in ('.', 'Screens'):
                return None
        elif not (name == folder.name + '.nfo'
                  or re.fullmatch(r'Screens/screen\d+\.jpg', name)
                  or re.fullmatch(r'Torrent Downloaded From +[\w.-]+ *\.txt', name)):
            return None
    return members


def transfer(src, dst, action, key, guard, recheck=lambda: None):
    preserved = guard()
    before = tree(src)
    if any(len(Path(name).parts) != 1 or info[0] is None
           for name, info in before.items() if name != '.'):
        raise ValueError('nested tree needs separate review')
    if os.path.lexists(dst):
        review = dict(action='retire', **inventory(src, dst))
    else:
        review = dict(action='copy', source=str(src.resolve(strict=True)),
                      destination=str(dst.resolve()), members=before)
    if preserved:
        review['preserved'] = preserved
    token = digest(review)
    if action == 'plan':
        return dict(review, review=token)
    if action != review['action'] or key != token:
        raise ValueError('stale selection or wrong stage')
    if action == 'retire':
        pair = {k: v for k, v in review.items() if k not in ('action', 'preserved')}

        def unchanged():
            if guard() != preserved:
                raise ValueError('alias changed during verification')

        apply(src, dst, pair, digest(pair), unchanged, recheck)
        return dict(action='retired', destination=pair['keeper'], files=len(before)-1)
    if shutil.disk_usage(dst.parent).free < sum(v[0] or 0 for v in before.values()):
        raise ValueError('insufficient free space')
    recheck()
    dst.mkdir()
    # Never overwrite a partial transfer. On interruption retain both for review.
    with ExitStack() as stack:
        def pin(path):
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            return fd

        left, right = pin(src), pin(dst)
        if os.fstat(left).st_ino != before['.'][1]:
            raise ValueError('source directory changed')
        for name, info in before.items():
            if name == '.':
                continue
            recheck()
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=left), 'rb') as reader:
                if os.fstat(reader.fileno()).st_ino != info[1]:
                    raise ValueError('source changed')
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(name, flags, dir_fd=right), 'wb') as writer:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
                    writer.flush()
                    os.utime(writer.fileno(), ns=(info[2], info[2]))
                    os.fsync(writer.fileno())
        if dst.lstat().st_ino != os.fstat(right).st_ino:
            raise ValueError('destination directory changed')
    if tree(src) != before:
        raise ValueError('source changed; retain both')
    return transfer(src, dst, 'plan', '', guard, recheck)


def main(action):
    old, new = ANIME_FINAL.parent, WESTERN_FINAL.parent
    roots = [base/lane for base in (old, new) for lane in LANES]
    source = Path(os.environ['MEDIA_WESTERN_SOURCE'])
    if source.parent not in roots[:2] or source.name == '..' or not identity(source.name)[1]:
        raise ValueError('expected a direct, season-marked child of the old Western roots')
    dest = new/source.relative_to(old)
    with PinnedPaths(roots, write=action != 'plan') as pins:
        bases = {root: pins.resolve(root) for root in roots}
        if any(base.resolve(strict=True) != root for root, base in bases.items()):
            raise ValueError('noncanonical root')

        def guard():
            pins.recheck()
            preserved = {}
            for root, base in bases.items():
                for child in base.iterdir():
                    if root/child.name not in (source, dest) and related(identity(source.name), identity(child.name)):
                        extras = release_extras(child) if root.name == '_ws2sort' else None
                        if not extras:
                            raise ValueError(f'alias needs review: {root/child.name}')
                        preserved[str(root/child.name)] = extras
            watched = [source, dest, *map(Path, preserved)]
            busy = consumers([path for folder in watched for path in claim_paths(folder)])
            if busy:
                raise ValueError(str(busy))
            for entry in Path('/proc').glob('[0-9]*/fd/*'):
                try:
                    path = Path(os.readlink(entry))
                except (FileNotFoundError, PermissionError, ProcessLookupError):
                    continue
                if any(path.is_relative_to(folder) for folder in watched):
                    raise ValueError(f'open handle: {entry}')
            pins.recheck()
            return preserved

        result = transfer(bases[source.parent]/source.name, bases[dest.parent]/dest.name,
                          action, os.getenv('MEDIA_WESTERN_REVIEW'), guard, pins.recheck)
        print(json.dumps(result))


if __name__ == '__main__':
    main(sys.argv[1])

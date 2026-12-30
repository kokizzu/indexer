"""Preview Western series migration; never move, overwrite or delete media."""
import json
import re
import sqlite3
import stat
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from media_mount_guard import PinnedPaths
from sort_finished_qbt_current import (ANIME_FINAL, WESTERN_DOWNLOAD_ALIAS, WESTERN_FINAL,
                                       QbtClient, REPO, format_episode_marker)


LANES = ('_ws', '_ws2sort')
STAGING = WESTERN_FINAL.parent / '_ws2sort'


def claim_paths(root):
    # Lexical aliases can add a hold, never redirect a filesystem operation.
    yield root
    if root.is_relative_to(STAGING):
        yield WESTERN_DOWNLOAD_ALIAS / root.relative_to(STAGING)


def identity(name):
    stem = name.split('[', 1)[0]
    season = re.search(r'(?i)(?:^|[ ._(-])s(?:eason[ ._]*)?(\d+)(?!\d)', stem)
    if season:
        stem = stem[:season.start()]
    stem = re.sub(r'(?<!\d)(?:19|20)\d{2}(?!\d)', '', stem)
    keys = {re.sub(r'[\W_]', '', part.casefold()) for part in stem.split(',')}
    return keys - {''}, int(season[1]) if season else None


def related(left, right):
    a, x = left
    b, y = right
    return bool(a & b) and (x is None or y is None or x == y)


def kind(mode):
    if stat.S_ISDIR(mode):
        return 'directory'
    return 'file' if stat.S_ISREG(mode) else 'special'


def inspect_tree(src, dst, resolve):
    # Do not follow links, including when an ancestor on the target is a file.
    def walk(rel, blocked):
        source = resolve(src) / rel
        meta = source.lstat()
        origin = kind(meta.st_mode)
        target = None
        if not blocked:
            try:
                target = kind((resolve(dst.parent) / dst.name / rel).lstat().st_mode)
            except FileNotFoundError:
                pass
        conflict = 'blocked-parent' if blocked else ''
        if target:
            conflict = origin + '/' + target
        yield dict(source=str(src/rel), destination=str(dst/rel), kind=origin,
                   size=meta.st_size if origin == 'file' else 0, mtime_ns=meta.st_mtime_ns,
                   conflict=conflict)
        if origin == 'directory':
            for child in sorted(source.iterdir()):
                yield from walk(rel/child.name, blocked or target not in (None, 'directory'))
    return list(walk(Path(), False))


def alias_conflicts(src, aliases, entries, resolve):
    """Compare the literal relative paths only; unlike names need edition review."""
    conflicts = []
    for alias in aliases:
        # inspect_tree emits parents before children. Only descend into real
        # directories, and list each once instead of probing every absent file.
        children = {}
        blocked = set()
        for entry in entries:
            rel = Path(entry['source']).relative_to(src)
            target = alias/rel
            sizes = {}
            if target.parent in blocked:
                conflict = 'blocked-parent'
                blocked.add(target)
            else:
                if target != alias and target.name not in children.get(target.parent, ()):
                    continue
                path = resolve(alias)/rel
                meta = path.lstat()
                actual = kind(meta.st_mode)
                if entry['kind'] == actual == 'file':
                    sizes = dict(source_size=entry['size'], destination_size=meta.st_size)
                if entry['kind'] == actual == 'directory':
                    children[target] = {p.name for p in path.iterdir()}
                    continue
                conflict = entry['kind'] + '/' + actual
                blocked.add(target)
            conflicts.append(dict(source=entry['source'], destination=str(target), conflict=conflict, **sizes))
    return conflicts


def staging_preview(src, dst, aliases, entries, resolve):
    """Preview only: never substitute for the literal plan or clear a consumer hold."""
    if (src.parent.name != '_ws2sort' or len(aliases) != 1 or len(entries) != 2
            or entries[0]['kind'] != 'directory' or entries[1]['kind'] != 'file'
            or not entries[1]['size'] or any(e['conflict'] for e in entries)):
        return None
    match = re.fullmatch(r'(.+) S(\d+) \[[\d,-]+of_w0\]', src.name)
    if not match:
        return None
    prefix = src.name.split(' [')[0]
    folder = aliases[0]
    if folder.parent != dst.parent or not re.fullmatch(re.escape(prefix) + r' \[[\d,-]+of_w0\]', folder.name):
        return None
    if not stat.S_ISDIR(resolve(folder).lstat().st_mode):
        return None
    title = re.escape(match[1]).replace(r'\ ', r'[ ._-]+')
    episode = re.compile(rf'{title}[ ._-]+S{match[2]}E(\d+)(?:\..*)?\.mkv', re.I)
    source = Path(entries[1]['source'])
    numbers = set()
    for file in [resolve(src)/source.name, *resolve(folder).iterdir()]:
        meta = file.lstat()
        if not stat.S_ISREG(meta.st_mode) or not meta.st_size:
            return None
        tag = episode.fullmatch(file.name)
        if not tag or re.search(r'(?i)E\d+', file.name[tag.end(1):]):
            return None
        number = int(tag[1])
        if not number or number in numbers:
            return None
        numbers.add(number)
    if len(numbers) < 2:
        return None
    renamed = folder.with_name(prefix + ' ' + format_episode_marker(numbers))
    if len(renamed.name.encode()) > 255:
        return None
    return dict(existing=str(folder), renamed=str(renamed), source=str(source),
                destination=str(renamed/source.name))


def plan(old, new, managed, resolve=lambda p: p):
    titles = {}
    for root in (old, new):
        for lane in LANES:
            base = root/lane
            pinned = resolve(base)
            if not stat.S_ISDIR(pinned.lstat().st_mode):
                raise ValueError(f'not a directory: {base}')
            for entry in sorted(pinned.iterdir()):
                titles[base/entry.name] = identity(entry.name)
    for src, key in titles.items():
        if src.parent.parent != old:
            continue
        dst = new/src.relative_to(old)
        aliases = sorted(p for p in titles if p not in (src, dst) and related(key, titles[p]))
        affected = [src, dst, *aliases]
        owners = sorted({str(p) for p in managed if any(
            p.is_relative_to(d) or d.is_relative_to(p) for d in affected)})
        entries = inspect_tree(src, dst, resolve)
        row = dict(source=str(src), destination=str(dst), aliases=list(map(str, aliases)),
                   managed=owners, entries=entries, size=sum(e['size'] for e in entries))
        try:
            row['alias_conflicts'] = alias_conflicts(src, aliases, entries, resolve)
            preview = staging_preview(src, dst, aliases, entries, resolve)
            if preview:
                row['merge_preview'] = preview
        except (OSError, ValueError) as exc:
            row['preview_error'] = str(exc)
        yield row


def managed_paths(client, roots, claims=None):
    managed = set()

    def reserve(path, info):
        managed.add(path)
        if claims is not None:
            claims.setdefault(str(path), {})[info['hash']] = info

    for info in client.info():
        for field in ('content_path', 'save_path', 'download_path'):
            path = Path(info.get(field) or '')
            if path.is_relative_to(WESTERN_DOWNLOAD_ALIAS) and STAGING in roots:
                path = STAGING / path.relative_to(WESTERN_DOWNLOAD_ALIAS)
            if not path.is_absolute() or not any(path.is_relative_to(root) for root in roots):
                continue
            if path in roots and field != 'content_path':
                files = client.files(info['hash'])
                members = [Path(f.get('name') or '') for f in files]
                if members and all(p.parts and not p.is_absolute() and '..' not in p.parts for p in members):
                    for member in members:
                        reserve(path / member, info)
                    continue
            reserve(path, info)
    return managed


def attach_qbt_owners(rows, client, claims):
    # Keep original qB paths alongside normalized holds. An unselected member
    # still reserves its path, and an Indexer job is not a torrent owner.
    for row in rows:
        owners = {}
        for path in row['managed']:
            for digest, info in claims.get(path, {}).items():
                if digest not in owners:
                    owner = {key: info.get(key) for key in
                             ('hash', 'save_path', 'content_path', 'download_path')}
                    owner['paths'] = []
                    owner['members'] = [{key: member.get(key) for key in ('name', 'size', 'priority')}
                                        for member in client.files(digest)]
                    owners[digest] = owner
                owners[digest]['paths'].append(path)
        row['qbt_owners'] = [owners[digest] for digest in sorted(owners)]


def annotate_indexer(rows, db):
    # Scan the queue once. A job spanning both sides still counts only once per tree.
    trees = defaultdict(set)
    ancestors = defaultdict(set)
    roles = [defaultdict(Counter) for _ in rows]
    for index, row in enumerate(rows):
        roots = [('source', row['source']), ('destination', row['destination'])]
        roots.extend(('alias', path) for path in row['aliases'])
        for role, root in roots:
            for candidate in claim_paths(Path(root)):
                trees[str(candidate)].add((index, role))
                for parent in candidate.parents:
                    ancestors[str(parent)].add((index, role))
        for path in row.get('managed', ()):
            for role in {role for role, root in roots if
                         Path(path).is_relative_to(root) or Path(root).is_relative_to(path)}:
                roles[index][role]['qbt'] += 1
    counts = [Counter() for _ in rows]
    claims = [set(row.get('managed', ())) for row in rows]
    for state, source, destination in db.execute("""
        SELECT i.state, i.source_path, i.destination_path
        FROM media_ops_items i JOIN media_ops_runs r ON r.id=i.run_id
        WHERE r.status IN ('queued','running','interrupted')
          AND i.state IN ('pending','running')
    """):
        touched = set()
        for path in (source, destination):
            if not path:
                continue
            key = path.rstrip('/') or '/'
            matches = set(ancestors.get(key, ()))
            while key:
                matches.update(trees.get(key, ()))
                key = key.rpartition('/')[0]
            for index, _ in matches:
                claims[index].add(path)
            touched.update(matches)
        # One item can block both endpoints, but is still one job in the row total.
        for index, role in touched:
            roles[index][role][state] += 1
        for index in {i for i, _ in touched}:
            counts[index][state] += 1
    for row, count, paths, by_role in zip(rows, counts, claims, roles):
        row['indexer'] = dict(count)
        row['claims_by_role'] = dict(by_role)
        row['managed'] = sorted(paths)


def main():
    old, new = ANIME_FINAL.parent, WESTERN_FINAL.parent
    roots = [root/lane for root in (old, new) for lane in LANES]
    with PinnedPaths(roots) as pins:
        for root in roots:
            if root.resolve(strict=True) != root:
                raise ValueError(f'unexpected link: {root}')
        client = QbtClient()
        claims = {}
        managed = managed_paths(client, roots, claims)
        # Pin each library root, not individual children which may be symlinks.
        bases = {root:pins.resolve(root) for root in roots}

        def resolve(path):
            if path in bases:
                return bases[path]
            return bases[path.parent]/path.name

        rows = list(plan(old, new, managed, resolve))
        attach_qbt_owners(rows, client, claims)
        database = REPO / 'state/media-sort/progress.sqlite'
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
            annotate_indexer(rows, db)
        pins.recheck()
        print(json.dumps(rows, ensure_ascii=False))


if __name__ == '__main__':
    main()

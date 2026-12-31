"""Preview a detached regular/uncensored season pair; never delete by title alone."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

from media_mount_guard import PinnedPaths
from sort_finished_qbt_current import ANIME_FINAL, QbtClient, REPO


def tree(root):
    result = {}
    device = root.parent.stat().st_dev

    def visit(path):
        info = path.lstat()
        if info.st_dev != device or info.st_uid != os.getuid():
            raise ValueError(f"unexpected volume or owner: {path}")
        directory = stat.S_ISDIR(info.st_mode)
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError(f"not a single regular file: {path}")
        name = str(path.relative_to(root))
        result[name] = [None if directory else info.st_size, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)

    visit(root)
    if result["."][0] is not None or not any(value[0] for value in result.values()):
        raise ValueError("empty or non-directory scope")
    return result


def inventory(source, keeper):
    left, right = tree(source), tree(keeper)
    if left.keys() != right.keys() or any(left[key][0] != right[key][0] for key in left):
        raise ValueError("distinct member names, types or sizes; preserve both trees")
    return {"source": str(source.resolve(strict=True)), "keeper": str(keeper.resolve(strict=True)),
            "members": {key: [left[key], right[key]] for key in left}}


def digest(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def consumers(roots, *, exclude_hash=None):
    reasons = []
    def overlaps(path):
        return any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots)

    client = QbtClient()
    for item in client.info():
        if exclude_hash and item["hash"] == exclude_hash:
            continue
        save = Path(item["save_path"])
        content = Path(item.get("content_path") or save)
        if overlaps(content) or any(save.is_relative_to(root) for root in roots):
            reasons.append("qB content or save path overlaps")
        elif overlaps(save):
            files = client.files(item["hash"])
            if not files or any(overlaps(save / file["name"]) or ".." in Path(file["name"]).parts for file in files):
                reasons.append("qB manifest overlaps or unavailable")

    database = REPO / "state/media-sort/progress.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        for root in roots:
            prefix = str(root) + "/"
            count = db.execute("""
                SELECT count(*) FROM media_ops_items i JOIN media_ops_runs r ON r.id=i.run_id
                WHERE r.status IN ('queued','running','interrupted') AND i.state IN ('pending','running')
                AND (i.source_path=? OR instr(i.source_path,?)=1
                  OR i.destination_path=? OR instr(i.destination_path,?)=1)
                """, (str(root), prefix, str(root), prefix)).fetchone()[0]
            if count:
                reasons.append(f"{root.name}: {count} outstanding Indexer items")
    return reasons


def checked_parent(root, name, members, side):
    # Never follow an intermediate link if a directory changes after comparison.
    fd = os.open(root.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        relative = Path(".")
        for depth, part in enumerate((root.name, *Path(name).parent.parts)):
            child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if depth:
                relative /= part
            if os.fstat(fd).st_ino != members[str(relative)][side][1]:
                raise ValueError("directory changed after comparison")
        return fd
    except BaseException:
        os.close(fd)
        raise


def apply(source, keeper, plan, reviewed, guard, recheck=lambda: None):
    if reviewed != digest(plan):
        raise ValueError("selection changed or missing review digest")
    guard()
    if inventory(source, keeper) != plan:
        raise ValueError("inventory changed")
    files, directories = [], []
    for name, (left, _) in plan["members"].items():
        if left[0] is None:
            directories.append(name)
            continue
        with (source / name).open("rb") as a, (keeper / name).open("rb") as b:
            remaining = left[0]
            while remaining:
                block = a.read(min(remaining, 1024 * 1024))
                if not block or block != b.read(len(block)):
                    raise ValueError(f"byte mismatch: {name}")
                remaining -= len(block)
        files.append(name)
    guard()
    if inventory(source, keeper) != plan:
        raise ValueError("inventory changed during comparison")
    for name in files:
        recheck()
        parents = []
        try:
            leaf = Path(name).name
            for side, root in enumerate((source, keeper)):
                parents.append(checked_parent(root, name, plan["members"], side))
                info = os.stat(leaf, dir_fd=parents[-1], follow_symlinks=False)
                current = [info.st_size, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
                if not stat.S_ISREG(info.st_mode) or current != plan["members"][name][side]:
                    raise ValueError(f"member changed: {name}")
            os.unlink(leaf, dir_fd=parents[0])
        finally:
            for fd in parents:
                os.close(fd)
    for name in reversed(directories):
        recheck()
        parent = (os.open(source.parent, os.O_DIRECTORY | os.O_RDONLY) if name == "."
                  else checked_parent(source, name, plan["members"], 0))
        try:
            leaf = source.name if name == "." else Path(name).name
            if os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_ino != plan["members"][name][0][1]:
                raise ValueError(f"directory changed: {name}")
            os.rmdir(leaf, dir_fd=parent)
        finally:
            os.close(parent)
    recheck()
    if os.path.lexists(source) or tree(keeper) != {k: v[1] for k, v in plan["members"].items()}:
        raise ValueError("post-apply verification failed")


def main(mode):
    roots = [Path(os.environ[key]) for key in ("MEDIA_PAIR_SOURCE", "MEDIA_PAIR_KEEPER")]
    source, keeper = roots
    if any(p.parent != ANIME_FINAL for p in roots) or source == keeper:
        raise ValueError("two distinct direct children of the anime library required")
    if not re.search(r"\[\d+Ew0\]$", source.name) or not keeper.name.endswith("=unc"):
        raise ValueError("expected unmarked regular source and uncensored keeper")
    seasons = [re.findall(r"\bS\d+\b", p.name) for p in roots]
    if len(seasons[0]) != 1 or seasons[0] != seasons[1]:
        raise ValueError("season mismatch")
    with PinnedPaths(roots, write=mode == "apply") as pins:
        if any(root.resolve(strict=True) != root for root in roots):
            raise ValueError("noncanonical directory")
        left, right = map(pins.resolve, roots)
        plan = inventory(left, right)
        if mode == "plan":
            blocked = consumers(roots)
            pins.recheck()
            print(json.dumps({"selection": digest(plan), "blocked": blocked, **plan}))
            return

        def guard():
            pins.recheck()
            if os.environ.get("MEDIA_PAIR_CONSUMERS_CHECKED") != "1":
                raise ValueError("review active file users immediately before apply")
            blocked = consumers(roots)
            if blocked:
                raise ValueError("; ".join(blocked))
            pins.recheck()

        apply(left, right, plan, os.environ["MEDIA_PAIR_REVIEWED"], guard, pins.recheck)
        print(json.dumps({"removed": str(source), "preserved": str(keeper), "index_sync_required": True}))


if __name__ == "__main__":
    if sys.argv[1:] not in (["plan"], ["apply"]):
        raise SystemExit("provide plan or apply")
    main(sys.argv[1])

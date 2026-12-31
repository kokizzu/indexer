"""Read-only review for a staged movie with one known tracker note."""
import hashlib
import json
import os
from pathlib import Path
import re

from media_integrity_gate import inspect_cached_receipt
from media_library_roots import WESTERN_MOVIE_ROOT
from media_mount_guard import PinnedPaths
from movie_transfer import check_open_files, member
from season_pair import consumers, tree
from sort_finished_qbt_current import QbtClient, WESTERN_DOWNLOAD_ALIAS, review_holds, ws_root_for

NOTE = "[TGx]Downloaded from torrentgalaxy.to .txt"


def compare(source, keeper, expected):
    for path in (source, keeper):
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("receipt digest mismatch: " + str(path))


def preview(client, pins, key, keeper):
    if (not re.fullmatch("[a-f0-9]{40}", key) or keeper.suffix.lower() != ".mkv"
            or not keeper.is_absolute() or ".." in keeper.parts
            or keeper.parent.parent.parent != WESTERN_MOVIE_ROOT
            or not re.fullmatch(r"_w[0-9]{4}", keeper.parents[1].name)):
        raise ValueError("expected an exact hash and a Western year-folder movie")
    rows = client.info(key)
    if len(rows) != 1:
        raise ValueError("missing or ambiguous torrent")
    row = rows[0]
    name = row["name"]
    alias = WESTERN_DOWNLOAD_ALIAS
    source = alias / name
    stage = ws_root_for(source)
    physical = stage / name
    if (row["hash"] != key or not name.endswith("[TGx]") or Path(name).name != name
            or row["progress"] != 1 or row["state"] not in ("stalledUP", "stoppedUP", "pausedUP")
            or row["save_path"] != str(alias) or row["content_path"] != str(source)):
        raise ValueError("not an idle completed Western staging folder")
    files = client.files(key)
    sizes = {f["name"]: f["size"] for f in files}
    if (len(files) != 2 or sizes.get(name + "/" + NOTE) != 718
            or sizes.get(name + "/" + keeper.name, 0) <= 0
            or any(f["priority"] <= 0 or f["progress"] != 1 for f in files)):
        raise ValueError("unexpected manifest or selection")

    def snapshot():
        pins.recheck()
        if (not alias.is_symlink() or alias.readlink() != stage or source.resolve(strict=True) != physical
                or keeper.resolve(strict=True) != keeper):
            raise ValueError("staging link or keeper changed")
        folder = pins.resolve(physical)
        if set(p.name for p in folder.iterdir()) != {NOTE, keeper.name}:
            raise ValueError("unexpected directory members")
        entries = tree(folder)
        retained = member(pins.resolve(keeper))
        if (len(entries) != 3 or entries[NOTE][0] != 718
                or entries[keeper.name][0] != sizes[name + "/" + keeper.name]
                or retained[keeper.name][0] != entries[keeper.name][0]):
            raise ValueError("unexpected folder or size")
        return entries, retained

    before = snapshot()
    roots = [source, physical, keeper]
    watched = {str(root / child) for root in roots[:2] for child in (NOTE, keeper.name)}
    holds = consumers(roots, exclude_hash=key)
    if key in review_holds():
        holds.append("explicit review hold")
    try:
        check_open_files(watched | {str(keeper)})
        receipt = inspect_cached_receipt(keeper)
        if (receipt["full_decode"] != "pass" or not receipt["english_subtitle_streams"]
                or receipt["size"] != before[0][keeper.name][0]):
            holds.append("missing playback or English subtitle proof")
    except ValueError as exc:
        holds.append(str(exc))
    if not holds:
        compare(pins.resolve(physical) / keeper.name, pins.resolve(keeper), receipt["sha256"])
    if snapshot() != before:
        raise ValueError("identity changed during review")
    return dict(status="held" if holds else "review", holds=holds, hash=key, alias=str(source),
                folder=str(physical), members=before[0], keeper=str(keeper), retained=before[1],
                matched_sha256=None if holds else receipt["sha256"])


if __name__ == "__main__":
    movie = Path(os.environ["QBT_REMOVE_KEEPER"])
    roots = [WESTERN_DOWNLOAD_ALIAS.parent, ws_root_for(WESTERN_DOWNLOAD_ALIAS), WESTERN_MOVIE_ROOT]
    with PinnedPaths(roots, write=True) as mounts:
        print(json.dumps(preview(QbtClient(), mounts, os.environ["QBT_REMOVE_HASH"], movie)))

#!/usr/bin/env python3
"""Compare repeated season/episode discovery with an in-memory index snapshot."""

from __future__ import annotations

import argparse
import importlib.util
import statistics
import sys
import tempfile
import time
from pathlib import Path


SCRIPT = Path(__file__).with_name("sort_finished_qbt_current.py")
SPEC = importlib.util.spec_from_file_location("sort_finished_qbt_current_benchmark", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def timed_lookup(
    root: Path, repeats: int, indexed: bool, lookups_per_folder: int,
) -> tuple[float, tuple[int, int]]:
    root_key = ((str(root), "anime", 1),)

    def run() -> tuple[int, int]:
        MODULE.existing_season_folders.cache_clear()
        folders = MODULE.existing_season_folders(root_key)
        episodes = 0
        for _family, _root, season, title, path, _total in folders:
            current = set()
            for _ in range(lookups_per_folder):
                if not indexed:
                    MODULE._EPISODE_SET_CACHE.clear()
                current = MODULE.episode_set(Path(path), season, (title,))
            episodes += len(current)
        return len(folders), episodes

    measurements = []
    expected = None
    for _ in range(repeats):
        started = time.perf_counter()
        result = run()
        measurements.append(time.perf_counter() - started)
        if expected is None:
            expected = result
        elif result != expected:
            raise RuntimeError(f"lookup result changed across repeats: {expected} vs {result}")
    return statistics.median(measurements), expected or (0, 0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--folders", type=int, default=1000)
    parser.add_argument("--episodes", type=int, default=24)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--lookups-per-folder", type=int, default=4)
    args = parser.parse_args()
    if min(args.folders, args.episodes, args.repeat, args.lookups_per_folder) < 1:
        parser.error("folders, episodes, repeat, and lookups-per-folder must be positive")

    with tempfile.TemporaryDirectory(prefix="indexer-media-index-bench-") as temporary:
        root = Path(temporary) / "_as"
        root.mkdir()
        folders: list[Path] = []
        for index in range(args.folders):
            folder = root / f"Synthetic Show {index:04d} S01 [{args.episodes}of_w0]"
            folder.mkdir()
            folders.append(folder)
            for episode in range(1, args.episodes + 1):
                (folder / f"Synthetic.Show.{index:04d}.S01E{episode:02d}.mkv").touch()

        MODULE.reset_library_index()
        filesystem_seconds, filesystem_result = timed_lookup(
            root, args.repeat, indexed=False, lookups_per_folder=args.lookups_per_folder
        )

        indexed_entries = []
        paths = [root, *folders]
        for folder in folders:
            paths.extend(folder.iterdir())
        for path in paths:
            stat = path.stat()
            is_dir = path.is_dir()
            indexed_entries.append({
                "path": str(path),
                "dir": str(path.parent),
                "base": path.name,
                "ext": "" if is_dir else path.suffix.lower(),
                "root": str(root),
                "rootKind": "sorted",
                "is_dir": int(is_dir),
                "size": stat.st_size,
                "modifiedAt": stat.st_mtime_ns // 1_000_000,
            })
        install_started = time.perf_counter()
        indexed_count = MODULE.install_library_index(indexed_entries)
        install_seconds = time.perf_counter() - install_started
        index_seconds, index_result = timed_lookup(
            root, args.repeat, indexed=True, lookups_per_folder=args.lookups_per_folder
        )
        if filesystem_result != index_result:
            raise RuntimeError(f"filesystem/index result mismatch: {filesystem_result} vs {index_result}")

        speedup = filesystem_seconds / index_seconds if index_seconds else float("inf")
        print(
            f"folders={args.folders} episodes={args.folders * args.episodes} indexed_entries={indexed_count} "
            f"repeat={args.repeat} lookups_per_folder={args.lookups_per_folder} "
            f"result={index_result[0]}_seasons/{index_result[1]}_episodes"
        )
        print(
            f"filesystem_median_ms={filesystem_seconds * 1000:.2f} "
            f"index_lookup_median_ms={index_seconds * 1000:.2f} "
            f"snapshot_install_ms={install_seconds * 1000:.2f} speedup={speedup:.2f}x"
        )


if __name__ == "__main__":
    main()

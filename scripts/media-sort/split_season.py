"""Prepare a no-delete anime alias plan for complementary episode runs."""
import os
from pathlib import Path
import re

import reconcile_anime_alias_folders as alias
from sort_finished_qbt_current import ANIME_FINAL, ANIME_STAGING, norm, preflight_media_paths


def coverage(names, title, season, total):
    keys = {norm(part) for part in title.split(", ") if norm(part)}
    numbers = []
    specials = title.partition(", ")[0].endswith(" Special")
    for name in names:
        if season == 1 and specials:
            match = re.fullmatch(r"\[DeadFish\] (.+?) - (\d{2}) - Special \[BD\]\[720p\]\[AAC\]\.mp4", name)
            if not match or norm(match[1] + " Special") not in keys:
                raise ValueError(f"unexpected special: {name}")
            numbers.append(int(match[2]))
            continue
        if season == 1:
            release = re.fullmatch(r"\[SubsPlease\] (.+?) - (\d{2}) \(480p\) \[[0-9A-F]{8}\]\.mkv", name)
            if release and norm(release[1]) in keys:
                numbers.append(int(release[2]))
                continue
        match = re.fullmatch(r"(.+?)\.S(\d+)E(\d+)(?:\.\d{3,4}p\..+)?\.mkv", name, re.I)
        if not match or norm(match[1]) not in keys or int(match[2]) != season:
            raise ValueError(f"unexpected season member: {name}")
        numbers.append(int(match[3]))
    if total < 2 or sorted(numbers) != list(range(1, total + 1)):
        raise ValueError("season has gaps or duplicate numbers")


def main():
    source = Path(os.environ["MEDIA_SORT_ALIAS_SOURCE"])
    canonical = Path(os.environ["MEDIA_SORT_ALIAS_CANONICAL"])
    season = int(os.environ["MEDIA_SORT_MARKER_SEASON"])
    total = int(os.environ["MEDIA_SORT_MARKER_TOTAL"])
    title = os.environ["MEDIA_SPLIT_TITLE"]
    if source.parent != ANIME_STAGING or canonical.parent != ANIME_FINAL or ".." in (source.name, canonical.name):
        raise ValueError("expected direct staging and final folders")
    if not title.strip() or "/" in title or season < 1:
        raise ValueError("invalid title or season")
    if (alias.STATE_DIR.parent != alias.REPO / "state/media-sort"
            or alias.STATE_DIR.is_symlink() or alias.STATE_DIR.exists()):
        raise ValueError("use a new private state directory under state/media-sort")
    preflight_media_paths([source, canonical], False)
    names = []
    for folder in (source, canonical):
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"unexpected directory: {folder}")
        for path in folder.iterdir():
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"unexpected member: {path}")
            names.append(path.name)
    coverage(names, title, season, total)
    spec = dict(key="split-season", source=str(source), canonical=str(canonical),
                display=title, season=season, total=total, destination_base=f"{title} S{season:02d}",
                verify_all_episodes=True, allow_singletons=True)
    plan = alias.build_plan((spec,))
    record = plan["records"][0]
    if record["losers"] or len(record["keepers"]) != total or record["episodes"] != list(range(1, total + 1)):
        raise ValueError("unexpected alias plan")
    if sorted(names) != sorted(Path(item["path"]).name for item in record["inventory"]):
        raise ValueError("season changed during planning")
    alias.STATE_DIR.mkdir(mode=0o700)
    alias.atomic_json(alias.PLAN, plan)
    for move in record["moves"]:
        print("MOVE", move["source"], "->", move["destination"])
    print("RENAME", canonical, "->", record["destination"])
    print("REMOVE EMPTY", source)


if __name__ == "__main__":
    main()

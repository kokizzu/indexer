#!/usr/bin/env python3
"""Correct known legacy destination names in the completed-qB sort plan."""

from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path


PLAN = Path(os.environ.get("MEDIA_SORT_STATE_DIR", "state/media-sort/sorter")) / "sort_finished_qbt_current_plan.tsv"

CANONICAL = {
    "Black Torch": "/media/kyz/sshflashtor/_as/Black Torch S01 [12Ew0]",
    "Grand Blue Dreaming": "/media/kyz/sshflashtor/_as/Grand Blue, Grand Blue Dreaming S03 [12Ew0]",
    "Grow Up Show Himawari": "/media/kyz/sshflashtor/_as/Grow Up Show, Grow Up Show Sunflower Circus S01 [13Ew0]",
    "Hanaori-san wa Tensei": "/media/kyz/sshflashtor/_as/Hanaori-san wa Tensei shitemo Kenka ga Shitai, Hanaori-san Still Wants to Fight in the Next Life S01 [12Ew0]",
    "Otome Kaiju Caramelise": "/media/kyz/sshflashtor/_as/Otome Kaijuu Carameliser, Kaiju Girl Caramelise S01 [12Ew0]",
    "Tetsunabe no Jan!": "/media/kyz/sshflashtor/_as/Tetsunabe no Jan!, Iron Wok Jan! S01 [12Ew0]",
    "Yarikomizuki no Gamer": "/media/kyz/sshflashtor/_as/Yarikomizuki no Gamer wa Hai Settei no Isekai de Musou suru, Hell Mode The Hardcore Gamer Dominates in Another World with Garbage Balancing S02 [13Ew0]",
    "Kore Kaite Shine": "/media/kyz/sshflashtor/_as/Kore Kaite Shine, Draw This Then Die S01 [12Ew0]",
    "Let's Go Kaiki-gumi": "/media/kyz/sshflashtor/_as/Let's Go Kaiki-gumi S01 [12Ew0]",
    "Mebius Dust": "/media/kyz/sshflashtor/_as/Mebius Dust S01 [12Ew0]",
    "Rich Girl Caretaker": "/media/kyz/sshflashtor/_as/Saijo no Osewa, Rich Girl Caretaker S01 [12Ew0]",
    "TOUGEN ANKI": "/media/kyz/sshflashtor/_as-new/Tougen Anki S02 [1of_w0]",
}


def replacement_for(row: dict[str, str]) -> Path | None:
    if row.get("status") != "apply" or row.get("action") != "move_remove_qbt":
        return None
    name = row.get("qbt_name", "")
    for needle, destination in CANONICAL.items():
        if needle in name:
            return Path(destination)
    if "Paranormal Caught on Camera" in name:
        current = row.get("destination_dir", "")
        if "/_ws2sort/" in current:
            return Path("/media/kyz/Sea8TBG/Downloads/_ws2sort/Paranormal Caught on Camera S12 [4of_w0]")
    return None


def replace_path_text(value: str, old: str, new: str) -> str:
    return value.replace(old, new)


def main() -> int:
    if not PLAN.is_file():
        print(f"missing_plan\t{PLAN}")
        return 2
    with PLAN.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    changes: list[tuple[str, str, str]] = []
    for row in rows:
        new_dir = replacement_for(row)
        old_dir = row.get("destination_dir", "")
        if not new_dir or not old_dir or str(new_dir) == old_dir:
            continue
        old_text = old_dir
        new_text = str(new_dir)
        row["destination_dir"] = new_text
        row["destination"] = replace_path_text(row.get("destination", ""), old_text, new_text)
        row["rename_from"] = replace_path_text(row.get("rename_from", ""), old_text, new_text)
        row["merge_plan"] = replace_path_text(row.get("merge_plan", ""), old_text, new_text)
        changes.append((row.get("qbt_name", ""), old_text, new_text))

    if os.environ.get("PLAN_MODE", "plan") == "apply" and changes:
        PLAN.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=PLAN.parent, delete=False) as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
            staged = Path(handle.name)
        staged.replace(PLAN)

    print(f"plan\t{PLAN}")
    print(f"changes\t{len(changes)}")
    for name, old, new in changes:
        print(f"change\t{name}\t{old}\t{new}")
    print(f"mode\t{os.environ.get('PLAN_MODE', 'plan')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

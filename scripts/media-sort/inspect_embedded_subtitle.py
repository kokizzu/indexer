#!/usr/bin/env python3
"""Inspect one embedded text subtitle without creating sidecar files."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from rename_verified_movie_folder import verify_english_srt_text


TIMESTAMP = re.compile(
    r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s+-->\s+\d{2}:\d{2}:\d{2}[,.]\d{3}"
)


def inspect_embedded_subtitle(path: Path, stream_index: int) -> dict[str, object]:
    path = Path(path).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError(f"media path must be an absolute regular file: {path}")
    if stream_index < 0:
        raise ValueError("subtitle stream index must be non-negative")

    command = [
        "ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", f"0:{stream_index}",
        "-c:s", "srt", "-f", "srt", "pipe:1",
    ]
    try:
        result = subprocess.run(command, capture_output=True, check=False, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"subtitle extraction failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[-500:]
        raise ValueError(f"subtitle extraction failed: {detail or result.returncode}")

    text = result.stdout.decode("utf-8-sig", errors="replace")
    return {
        "path": str(path),
        "size": path.stat().st_size,
        "stream_index": stream_index,
        "subtitle_bytes": len(result.stdout),
        "cue_count": len(TIMESTAMP.findall(text)),
        "english_signal": verify_english_srt_text(text),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("media", type=Path)
    parser.add_argument("stream_index", type=int)
    args = parser.parse_args(argv[1:])
    try:
        print(json.dumps(inspect_embedded_subtitle(args.media, args.stream_index), sort_keys=True))
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

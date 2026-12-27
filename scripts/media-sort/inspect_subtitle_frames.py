"""Sample specific positions for manual subtitle review without creating sidecars."""
import base64
import json
import math
import os
from pathlib import Path
import stat
import subprocess

from media_integrity_gate import inspect_content_receipt, stat_identity
from media_mount_guard import PinnedPaths, preflight
from review_indexed_scope import cached_probe


def positions(duration, fractions):
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("invalid or missing receipt duration")
    if not 1 <= len(fractions) <= 6 or len(set(fractions)) != len(fractions):
        raise ValueError("specify one to six distinct positions")
    if not all(0 <= f < 1 for f in fractions):
        raise ValueError("expected fractional positions in [0,1)")
    return [round(duration * f, 3) for f in fractions]


def frame(fd, seconds):
    result = subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
        "-protocol_whitelist", "file", "-ss", str(seconds), "-i", f"/proc/self/fd/{fd}",
        "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=480:360:force_original_aspect_ratio=decrease",
        "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
    ], pass_fds=(fd,), capture_output=True, check=True, timeout=25)
    if not result.stdout:
        raise ValueError(f"no frame decoded at {seconds}s")
    return base64.b64encode(result.stdout).decode("ascii")


def inspect(original, pinned, fractions):
    info = pinned.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("expected regular media")
    probe = cached_probe(original, info)
    if probe:
        duration = float(probe.get("format", {}).get("duration") or 0)
    else:
        receipt = inspect_content_receipt(pinned)
        if receipt["receipt_status"] != "reusable_by_content_hash":
            raise ValueError("current file lacks a matching passing receipt")
        duration = float(receipt.get("duration") or 0)
    times = positions(duration, fractions)
    identity = stat_identity(original, info)
    with os.fdopen(os.open(pinned, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        if stat_identity(original, os.fstat(stream.fileno())) != identity:
            raise ValueError("file changed before sampling")
        frames = [dict(seconds=t, jpeg=frame(stream.fileno(), t)) for t in times]
    if stat_identity(original, pinned.lstat()) != identity:
        raise ValueError("file changed while sampling")
    return dict(path=str(original), duration=duration, frames=frames)


def main():
    path = Path(os.environ["MEDIA_SUBTITLE_FILE"])
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("expected absolute file path")
    fractions = [float(f) for f in os.getenv("MEDIA_SAMPLE_POSITIONS", "0.2,0.5,0.8").split(",")]
    preflight([path])
    with PinnedPaths([path]) as pins:
        pinned = pins.resolve(path)
        if pinned.resolve(strict=True) != path:
            raise ValueError("refusing path alias")
        result = inspect(path, pinned, fractions)
        pins.recheck()
    print(json.dumps(result))


if __name__ == "__main__":
    main()

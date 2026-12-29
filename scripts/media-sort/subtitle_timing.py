"""Read-only picture timing evidence for a subtitle donor and a playable copy."""

from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import statistics
import subprocess

from media_integrity_gate import stat_identity
from media_mount_guard import PinnedPaths
from review_indexed_scope import probe_metadata


POSITIONS = (.02, .17, .33, .50, .67, .83, .98)
OFFSETS = (0, -1, 1, -2, 2)


def frames(fd, at):
    # Limit stream discovery so a damaged audio track need not be decoded.
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", "-filter_threads", "1",
        "-protocol_whitelist", "file", "-an", "-sn", "-probesize", "32768", "-analyzeduration", "1",
        "-ss", str(at), "-i", f"/proc/self/fd/{fd}",
        "-map", "0:v:0", "-frames:v", "25", "-vf", "fps=25,scale=64:36,format=gray",
        "-threads", "1", "-f", "rawvideo", "pipe:1",
    ], pass_fds=(fd,), capture_output=True, check=True, timeout=30)
    size = 64 * 36
    if result.stderr or len(result.stdout) != 25 * size:
        raise ValueError(f"invalid video sample at {at}s ({len(result.stdout)} bytes)")
    return [result.stdout[i:i+size] for i in range(0, len(result.stdout), size)]


def compare(donor, keeper):
    if len(donor) != 5 or len(keeper) != 5:
        raise ValueError("incomplete sample")
    scores = []
    for left, right in zip(donor, keeper):
        if min(statistics.pstdev(left), statistics.pstdev(right)) < 5:
            raise ValueError("insufficient image variation")
        scores.append(statistics.correlation(left, right))
    return min(scores)


def aligned(samples):
    return len(samples) == len(POSITIONS) and all(score >= .95 for score in samples)


def global_offset(windows):
    # Require one consistent offset across all windows, even at scene cuts.
    scores = {i: [compare(donor[2::5], keeper[2+i::5]) for donor, keeper in windows]
              for i in OFFSETS}
    best = max(OFFSETS, key=lambda i: min(scores[i]))
    return best * 40, scores[best]


def inspect(paths):
    if len(paths) != 2 or any(not p.is_absolute() or ".." in p.parts or
                              p.suffix.lower() not in {".mkv", ".avi", ".mp4", ".m4v"} for p in paths):
        raise ValueError("expected two absolute video paths")
    with PinnedPaths(paths) as pins, ExitStack() as stack:
        streams, identities, durations = [], [], []
        for path in paths:
            pinned = pins.resolve(path)
            if pinned.resolve(strict=True) != path or not pinned.is_file():
                raise ValueError("expected regular files without aliases")
            stream = stack.enter_context(pinned.open("rb"))
            streams.append(stream.fileno())
            identities.append(stat_identity(path, os.fstat(stream.fileno())))
            meta, _ = probe_metadata(path, pinned)
            durations.append(float(meta["format"]["duration"]))
        if identities[0][1:3] == identities[1][1:3]:
            raise ValueError("same video")
        if not all(math.isfinite(t) and t >= 480 for t in durations) or abs(durations[0]-durations[1]) > 1:
            raise ValueError("expected comparable long-form durations")
        timestamps = [round(min(durations)*fraction, 3) for fraction in POSITIONS]
        windows = [tuple(frames(fd, t) for fd in streams) for t in timestamps]
        delay, samples = global_offset(windows)
        pins.recheck()
        for path, identity in zip(paths, identities):
            if identity != stat_identity(path, pins.resolve(path).lstat()):
                raise ValueError("file changed during sampling")
        return dict(donor=identities[0], keeper=identities[1], durations=durations,
                    sampled_alignment=aligned(samples), keeper_delay_ms=delay,
                    samples=[dict(seconds=t, min_correlation=round(score, 4))
                             for t, score in zip(timestamps, samples)])


if __name__ == "__main__":
    print(json.dumps(inspect([Path(os.environ[key]) for key in ("MEDIA_SUBTITLE_FILE", "MEDIA_AUDIT_FILE")])))

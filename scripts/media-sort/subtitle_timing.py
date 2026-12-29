"""Compare episode timing and optionally recover one reviewed English SRT."""

from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import struct
import subprocess
import sys

from inspect_embedded_subtitle import check_reviewed_track, inspect_tracks
from media_integrity_gate import inspect_cached_receipt, stat_identity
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


def audio_sample(fd, at):
    # A damaged video stream cannot establish sync. Decode only three seconds of audio.
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", "-filter_threads", "1",
        "-protocol_whitelist", "file", "-discard:v", "all", "-probesize", "32768", "-analyzeduration", "1",
        "-vn", "-sn", "-ss", str(at), "-i", f"/proc/self/fd/{fd}",
        # A timestamp cutoff can round down to 2999 samples after a fractional seek.
        "-map", "0:a:0", "-af", "aresample=1000,atrim=end_sample=3000",
        "-ac", "1", "-f", "s16le", "pipe:1",
    ], pass_fds=(fd,), capture_output=True, check=True, timeout=30)
    # Stream discovery can still report this video-only diagnostic before -discard:v.
    if len(result.stdout) != 6000 or any(not re.fullmatch(
            rb"\[h264 @ 0x[0-9a-f]+\] mmco: unref short failure", line)
            for line in result.stderr.splitlines()):
        raise ValueError(f"invalid audio sample at {at}s ({len(result.stdout)} bytes)")
    return struct.unpack("<3000h", result.stdout)


def audio_offset(windows):
    # At 1 kHz one sample is one millisecond. Require the same lag in every window.
    offsets = range(-40, 41)
    for donor, keeper in windows:
        if any(len(s) != 3000 or statistics.pstdev(s[100:-100]) < 100 for s in (donor, keeper)):
            raise ValueError("insufficient audio evidence")
    scores = {i: [statistics.correlation(a[100:-100], b[100+i:-100+i]) for a, b in windows]
              for i in offsets}
    best = max(offsets, key=lambda i: min(scores[i]))
    if not aligned(scores[best]):
        # Wider diagnostic only; never approve beyond one frame.
        evidence = []
        for a, b in windows:
            peak, lag = max((statistics.correlation(a[500:-500:8], b[500+i:-500+i:8]), i)
                            for i in range(-400, 401))
            evidence.append((lag, round(peak, 3)))
        raise ValueError(f"no consistent audio alignment; peaks (ms, score): {evidence}")
    return best, scores[best]


def inspect(paths, *, audio=False):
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
            if audio and sum(s.get("codec_type") == "audio" for s in meta["streams"]) != 1:
                raise ValueError("expected a single audio stream per release")
            durations.append(float(meta["format"]["duration"]))
        if identities[0][1:3] == identities[1][1:3]:
            raise ValueError("same video")
        if not all(math.isfinite(t) and t >= 480 for t in durations) or abs(durations[0]-durations[1]) > 1:
            raise ValueError("expected comparable long-form durations")
        timestamps = [round(min(durations)*fraction, 3) for fraction in POSITIONS]
        sample = audio_sample if audio else frames
        windows = [tuple(sample(fd, t) for fd in streams) for t in timestamps]
        delay, samples = (audio_offset if audio else global_offset)(windows)
        pins.recheck()
        for path, identity in zip(paths, identities):
            if identity != stat_identity(path, pins.resolve(path).lstat()):
                raise ValueError("file changed during sampling")
        return dict(donor=identities[0], keeper=identities[1], durations=durations,
                    **({"method": "audio"} if audio else {}),
                    sampled_alignment=aligned(samples), keeper_delay_ms=delay,
                    samples=[dict(seconds=t, min_correlation=round(score, 4))
                             for t, score in zip(timestamps, samples)])


def destination(donor, keeper):
    episode = re.compile(r"^(.+?[. _-]S\d{2}E\d{2,3})(?=\.|$)", re.I)
    def identity(path):
        stem = re.sub(r"^Urzila \(2026\) - (S01E\d{2}) - ", r"Urzila.\1.", path.stem)
        return episode.match(stem)
    a, b = identity(donor), identity(keeper)
    if (donor.parent != keeper.parent or donor.suffix.lower() != ".mkv" or not a or not b
            or a[1].casefold() != b[1].casefold()):
        raise ValueError("expected sibling releases of the same episode")
    for p in keeper.parent.iterdir():
        if (p.name.casefold().startswith(keeper.stem.casefold() + ".")
                and p.suffix.lower() in {".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".mks"}):
            raise ValueError("subtitle already present")
    return keeper.with_suffix(".eng.srt")


def publish(path, data, digest):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("subtitle bytes changed")
    with path.open("xb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    if path.read_bytes() != data:
        raise ValueError("subtitle verification failed; preserve for review")


def recover(paths, timing, review, apply):
    donor, keeper = paths
    if not timing["sampled_alignment"] or abs(timing["keeper_delay_ms"]) > 40:
        raise ValueError("subtitle timing requires manual review")
    with PinnedPaths(paths, write=apply) as pins:
        source, target = map(pins.resolve, paths)
        dest = destination(source, target)
        receipt = inspect_cached_receipt(keeper)
        if receipt["full_decode"] != "pass" or receipt["subtitle_streams"] != []:
            raise ValueError("expected a verified keeper with no embedded subtitles")
        rendered = {}
        track, = inspect_tracks(source, [review[0]], pass_fds=tuple(pins.fds.values()),
                                display_path=donor, rendered=rendered)
        check_reviewed_track(review, track, float(receipt["duration"]))
        plan = dict(timing=timing, track=track, keeper_sha256=receipt["sha256"],
                    destination=str(keeper.with_name(dest.name)))
        token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        pins.recheck()
        for key, path in zip(("donor", "keeper"), paths):
            if timing[key] != stat_identity(path, pins.resolve(path).lstat()):
                raise ValueError("episode changed since timing check")
        if apply:
            if os.environ.get("MEDIA_SUBTITLE_TOKEN") != token:
                raise ValueError("reviewed plan missing or changed")
            publish(destination(source, target), rendered[review[0]], review[1])
            pins.recheck()
        return dict(plan, token=token, installed=apply)


if __name__ == "__main__":
    paths = [Path(os.environ[key]) for key in ("MEDIA_SUBTITLE_FILE", "MEDIA_AUDIT_FILE")]
    result = inspect(paths, audio=os.getenv("MEDIA_SUBTITLE_AUDIO_SYNC") == "1")
    if sys.argv[1:]:
        if sys.argv[1:] not in (["plan"], ["apply"]):
            raise ValueError("expected plan or apply")
        review = [int(os.environ["MEDIA_SUBTITLE_STREAM"]), os.environ["MEDIA_SUBTITLE_SHA256"]]
        result = recover(paths, result, review, sys.argv[1] == "apply")
    print(json.dumps(result))

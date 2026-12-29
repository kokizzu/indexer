#!/usr/bin/env python3
"""Inspect selected text subtitles in one pass without creating sidecar files."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

from media_mount_guard import PinnedPaths, preflight
from rename_verified_movie_folder import ENGLISH_WORDS, verify_english_srt_text


TIMESTAMP = re.compile(
    r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s+-->\s+\d{2}:\d{2}:\d{2}[,.]\d{3}"
)


def parse_hints(raw: str) -> list[str]:
    hints = json.loads(raw)
    if (not isinstance(hints, list) or len(hints) > 64
            or any(not isinstance(h, str) or not h.strip() or len(h) > 100 for h in hints)):
        raise ValueError("MEDIA_SUBTITLE_HINTS must be a JSON array of up to 64 short phrases")
    return [" ".join(h.split()) for h in hints]


def inspect_embedded_subtitle(
    path: Path, stream_index: int, *, pass_fds: tuple[int, ...] = (),
    display_path: Path | None = None, hints: tuple[str, ...] = (),
) -> dict[str, object]:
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
        result = subprocess.run(
            command, capture_output=True, check=False, timeout=180, pass_fds=pass_fds,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"subtitle extraction failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[-500:]
        raise ValueError(f"subtitle extraction failed: {detail or result.returncode}")

    return evidence(display_path or path, path.stat().st_size, stream_index, result.stdout, hints=hints)


def cue_text_digest(text: str) -> str | None:
    """Ordered SRT cue text only, not evidence of timing, cut or audio equivalence."""
    return cue_comparison(text)[0]


def cue_comparison(text: str) -> tuple[str | None, str | None]:
    if not text.strip():
        return None, "empty stream"
    if "\ufffd" in text:
        return None, "invalid text encoding"
    digest = hashlib.sha256()
    blocks = re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").strip())
    for number, block in enumerate(blocks, 1):
        parts = block.split("\n", 2)
        if not parts[0].isdecimal():
            return None, (f"block {number}: invalid index "
                          f"({len(block)} characters, lines={len(block.splitlines())}, "
                          f"{len(TIMESTAMP.findall(block))} timestamps)")
        if len(parts) < 2 or not TIMESTAMP.fullmatch(parts[1]):
            return None, f"block {number}: invalid timing"
        if len(parts) < 3 or not parts[2].strip():
            return None, f"block {number}: empty cue"
        body = " ".join(parts[2].split())
        if TIMESTAMP.search(body):
            return None, f"block {number}: embedded timing"
        digest.update(body.encode("utf-8") + b"\n")
    return digest.hexdigest(), None


ENGLISH_PAIR = re.compile(
    r"\b(?:this is|that is|she was|he was|you know|do you|did you|are you|you are|i have|i am|"
    r"i was|i don['’]t|i can['’]t|i think|it was|it is|what do|what are|we have|you have|"
    r"have to|want to|going to|to the|of the|in the|on the|for the)\b", re.I)


def dialogue_distribution(text: str) -> dict:
    """Count cues containing common English pairs by timeline third, not a language verdict."""
    cues = []
    for block in re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").strip()):
        _, stamp, body = block.split("\n", 2)
        hours, minutes, seconds = map(int, stamp[:8].split(":"))
        cues.append((hours * 3600 + minutes * 60 + seconds, " ".join(body.split())))
    last = max(start for start, _ in cues)
    thirds = [dict(cues=0, english_pairs=0) for _ in range(3)]
    for start, body in cues:
        row = thirds[start * 3 // (last + 1)]
        row["cues"] += 1
        row["english_pairs"] += int(bool(ENGLISH_PAIR.search(body)))
    return {"last_cue_start_s": last, "thirds": thirds}


def evidence(path: Path, size: int, stream_index: int, data: bytes, *, hints=()):
    text = data.decode("utf-8-sig", errors="replace")
    digest, error = cue_comparison(text)
    diagnostics = {}
    if digest and hints:
        # Diagnostic only: count distinct cues, never print dialogue or infer an episode.
        blocks = re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").strip())
        bodies = [" ".join(block.split("\n", 2)[2].split()) for block in blocks]
        patterns = [re.compile(r"(?<!\w)" + re.escape(h) + r"(?!\w)", re.I) for h in hints]
        diagnostics["hint_cues"] = [sum(bool(p.search(b)) for b in bodies) for p in patterns]
    if error:
        diagnostics["cue_error"] = error
        # Diagnostic only: retain indices and untimed lines, never substitute
        # this for a parsed cue digest in track approval or recovery.
        if "\ufffd" not in text and TIMESTAMP.search(text):
            render = " ".join("<time>" if TIMESTAMP.fullmatch(line) else line for line in text.splitlines())
            diagnostics["untimed_render_sha256"] = hashlib.sha256(" ".join(render.split()).encode()).hexdigest()
            # Some ASS renders contain stray blocks. Keep partial language
            # evidence separate from the strict timing fields used for approval.
            blocks = re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").strip())
            valid = [block.strip() for block in blocks if cue_text_digest(block)]
            if valid:
                # Compare only parseable cues. Never let this partial evidence
                # populate the strict track digest or authorize a replacement.
                parsed = "\n\n".join(valid)
                times = "\n".join(block.split("\n", 2)[1] for block in valid)
                diagnostics["diagnostic_timing"] = {
                    "skipped_blocks": len(blocks) - len(valid),
                    "valid_cues": len(valid),
                    "valid_text_sha256": cue_text_digest(parsed),
                    "valid_times_sha256": hashlib.sha256(times.encode()).hexdigest(),
                    **dialogue_distribution(parsed),
                }
    return {
        **diagnostics,
        "path": str(path),
        "size": size,
        "stream_index": stream_index,
        "subtitle_bytes": len(data),
        # Compare the rendered SRT, not the original styling or video edition.
        "srt_sha256": hashlib.sha256(data).hexdigest(),
        "cue_text_sha256": digest,
        **(dialogue_distribution(text) if digest else {"last_cue_start_s": None, "thirds": []}),
        "cue_count": len(TIMESTAMP.findall(text)),
        "english_signal": verify_english_srt_text(text),
    }


def stream_indices(value: str) -> list[int]:
    indices = [int(part) for part in value.split(",")]
    if min(indices) < 0 or len(indices) > 64 or len(set(indices)) != len(indices):
        raise ValueError("expected 1-64 distinct non-negative indices")
    return indices


def inspect_tracks(path: Path, indices: list[int], *, pass_fds: tuple[int, ...], display_path: Path,
                   rendered: dict[int, bytes] | None = None):
    if path.is_symlink() or not path.is_absolute() or not path.is_file():
        raise ValueError("expected an absolute regular file")
    before = path.stat()
    limit = 2 * 1024 * 1024
    command = ["ffmpeg", "-v", "error", "-xerror", "-nostdin"]
    if rendered is not None:
        # A donor may have damaged audio. Only read its selected text stream.
        command.extend(["-protocol_whitelist", "file", "-an", "-probesize", "32768", "-analyzeduration", "1"])
    command.extend(["-i", str(path)])
    # Independent anonymous outputs avoid pipe backpressure and sidecars.
    with ExitStack() as stack:
        outputs = {}
        for index in indices:
            fd = os.memfd_create("subtitle")
            stack.callback(os.close, fd)
            outputs[index] = fd
            command.extend(["-map", f"0:{index}", "-c:s", "srt", "-fs", str(limit),
                            "-f", "srt", f"pipe:{fd}"])
        result = subprocess.run(command, capture_output=True, timeout=180,
                                pass_fds=(*pass_fds, *outputs.values()))
        after = path.stat()
        if result.returncode or result.stderr or not os.path.samestat(before, after) or (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("subtitle extraction failed or media changed")
        tracks = []
        for index, fd in outputs.items():
            data = os.pread(fd, limit, 0)
            if len(data) >= limit:
                raise ValueError(f"subtitle {index} reached extraction limit")
            track = evidence(display_path, before.st_size, index, data)
            if rendered is not None:
                rendered[index] = data
            # The single-stream common-word test also matches other languages.
            # Report a ranking hint only, never an automatic edition decision.
            track.pop("english_signal")
            words = re.findall(r"[^\W\d_]+", data.decode(errors="replace").casefold())
            track["english_word_ratio"] = round(sum(w in ENGLISH_WORDS for w in words) / max(1, len(words)), 4)
            tracks.append(track)
        return tracks


def check_reviewed_track(review: list, track: dict, duration: float) -> None:
    # The explicit SRT digest is the approval. Language hints alone cannot approve a track.
    if (review != [track["stream_index"], track["srt_sha256"]] or not track["cue_text_sha256"]
            or track["cue_count"] < 100 or not 0 < duration
            or not duration * 0.8 <= track["last_cue_start_s"] <= duration + 5
            or track["english_word_ratio"] < 0.25 or len(track["thirds"]) != 3
            or any(part["english_pairs"] < 5 for part in track["thirds"])):
        raise ValueError("reviewed English track changed or lacks full dialogue coverage")


def reviewed_english(path: Path, review: list, probe: dict) -> dict:
    if (not isinstance(review, list) or len(review) != 2 or type(review[0]) is not int
            or review[0] < 0 or not re.fullmatch("[0-9a-f]{64}", str(review[1]))):
        raise ValueError("expected [subtitle stream index, reviewed SRT SHA256]")
    with PinnedPaths([path]) as pinned:
        track, = inspect_tracks(pinned.resolve(path), [review[0]],
                                pass_fds=tuple(pinned.fds.values()), display_path=path)
        pinned.recheck()
    check_reviewed_track(review, track, float(probe["format"]["duration"]))
    return track


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("media", type=Path)
    parser.add_argument("stream_index", type=stream_indices, help="one index or comma-separated indices")
    args = parser.parse_args(argv[1:])
    try:
        path = args.media.expanduser()
        hints = parse_hints(os.environ.get("MEDIA_SUBTITLE_HINTS", "[]"))
        if hints and len(args.stream_index) != 1:
            raise ValueError("subtitle hints require one selected stream")
        preflight([path], False)
        with PinnedPaths([path]) as pinned:
            single = len(args.stream_index) == 1
            inspect = inspect_embedded_subtitle if single else inspect_tracks
            result = inspect(
                pinned.resolve(path), args.stream_index[0] if single else args.stream_index,
                pass_fds=tuple(pinned.fds.values()), display_path=path,
                **({"hints": tuple(hints)} if hints else {}),
            )
            pinned.recheck()
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

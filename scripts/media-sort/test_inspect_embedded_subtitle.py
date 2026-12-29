#!/usr/bin/env python3
"""Regression checks for embedded text-subtitle language inspection."""

from pathlib import Path
import contextlib
import hashlib
import io
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
import tempfile

import inspect_embedded_subtitle as MODULE


def main() -> None:
    sample = (b"1\n00:00:01,000 --> 00:00:02,000\nLady\nChaos! Lady Chaos.\n\n"
              b"2\n00:00:03,000 --> 00:00:04,000\nLady Chaosville. Private text.\n")
    plain = MODULE.evidence(Path("/library/ep"), 42, 2, sample)
    hints = MODULE.parse_hints('["lady chaos", "Lady.*", "chaos"]')
    report = MODULE.evidence(Path("/library/ep"), 42, 2, sample, hints=hints)
    assert report.pop("hint_cues") == [1, 0, 1]
    assert report == plain and "Private text" not in json.dumps(report)
    assert "hint_cues" not in MODULE.evidence(Path("/library/ep"), 42, 2, b"bad", hints=hints)
    for bad in ('"title"', '[1]', '[""]', json.dumps(["x"] * 65)):
        try:
            MODULE.parse_hints(bad)
        except ValueError:
            continue
        raise AssertionError(bad)

    track = dict(srt_sha256="b" * 64, cue_text_sha256="c" * 64, stream_index=2,
                 thirds=[{"english_pairs": n} for n in (18, 14, 17)], cue_count=316,
                 last_cue_start_s=1451, english_word_ratio=0.43)
    review = [2, "b" * 64]
    MODULE.check_reviewed_track(review, track, 1460)
    for changed in (dict(stream_index=3), dict(srt_sha256="a" * 64), dict(cue_text_sha256=None),
                    dict(english_word_ratio=0.02), dict(last_cue_start_s=78),
                    dict(thirds=[{"english_pairs": n} for n in (18, 0, 0)])):
        try:
            MODULE.check_reviewed_track(review, {**track, **changed}, 1460)
        except ValueError:
            continue
        raise AssertionError(changed)

    with tempfile.TemporaryDirectory() as temp:
        media = Path(temp) / "sample.mkv"
        media.write_bytes(b"media fixture")
        english = (
            "1\n00:00:01,000 --> 00:00:02,000\n"
            "This is the story and you know what we will do.\n\n"
            "2\n00:00:02,000 --> 00:00:03,000\n"
            "She was here with her friend, and they can see us.\n"
        ).encode()
        with patch.object(
            MODULE.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout=english, stderr=b""),
        ) as run:
            result = MODULE.inspect_embedded_subtitle(media, 2)
        assert result["english_signal"] is True, result
        assert result["cue_count"] == 2, result
        assert result["subtitle_bytes"] == len(english), result
        args = run.call_args.args[0]
        assert args[args.index("-map") + 1] == "0:2", args
        assert args[-3:] == ["-f", "srt", "pipe:1"], args
        assert "story and you know" not in json_text(result), result
        # Matching duration, byte count and cue count do not prove identical subtitles.
        with patch.object(
            MODULE.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout=english.replace(b"story", b"truth"), stderr=b""),
        ):
            revision = MODULE.inspect_embedded_subtitle(media, 2)
        assert revision["cue_count"] == result["cue_count"]
        assert revision["subtitle_bytes"] == result["subtitle_bytes"]
        assert revision["srt_sha256"] != result["srt_sha256"]
        assert revision["cue_text_sha256"] != result["cue_text_sha256"]
        shifted = english.replace(b"00:00:", b"00:04:").replace(b"the story", b"the\nstory")
        moved = MODULE.evidence(media, 10, 2, shifted.replace(b"\n", b"\r\n"))
        assert moved["srt_sha256"] != result["srt_sha256"]
        assert moved["cue_text_sha256"] == result["cue_text_sha256"]
        for malformed in (b"", b"not SRT", english + b"\n\ntrailing text", english.replace(b"story", b"\xff")):
            rejected = MODULE.evidence(media, 10, 2, malformed)
            assert rejected["cue_text_sha256"] is None
            assert rejected["cue_error"] and "trailing text" not in json_text(rejected)
        extra = MODULE.evidence(media, 10, 2, english + b"\n\ntrailing text")
        assert extra["cue_error"].startswith("block 3: invalid index")
        assert extra["cue_text_sha256"] is None
        hint = extra["untimed_render_sha256"]
        partial = extra["diagnostic_timing"]
        assert partial["valid_cues"] == 2 and partial["skipped_blocks"] == 1
        assert partial["valid_text_sha256"] == result["cue_text_sha256"]
        offset = MODULE.evidence(media, 10, 2, shifted + b"\n\nother text")["diagnostic_timing"]
        assert offset["valid_text_sha256"] == partial["valid_text_sha256"]
        assert offset["valid_times_sha256"] != partial["valid_times_sha256"]
        changed = MODULE.evidence(media, 10, 2, english.replace(b"story", b"truth") + b"\n\nbad")
        assert changed["diagnostic_timing"]["valid_text_sha256"] != partial["valid_text_sha256"]
        assert changed["diagnostic_timing"]["valid_times_sha256"] == partial["valid_times_sha256"]
        assert changed["cue_text_sha256"] is None and not changed["thirds"]
        assert hint == MODULE.evidence(media, 10, 2, shifted + b"\n\ntrailing text")["untimed_render_sha256"]
        assert hint != MODULE.evidence(media, 10, 2, english + b"\n\nother text")["untimed_render_sha256"]
        assert "untimed_render_sha256" not in MODULE.evidence(media, 10, 2, b"\xff")
        numbered = english.replace(b"the story", b"the story\n123")
        assert MODULE.evidence(media, 10, 2, numbered)["cue_text_sha256"] != result["cue_text_sha256"]

        french = (
            "1\n00:00:01,000 --> 00:00:02,000\n"
            "Bonjour, merci, comment allez-vous?\n"
        ).encode()
        with patch.object(
            MODULE.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout=french, stderr=b""),
        ):
            result = MODULE.inspect_embedded_subtitle(media, 2)
        assert result["english_signal"] is False, result
        # An English intro alone must not look like sustained English dialogue.
        mixed = english + b"\n" + french.replace(b"00:00:", b"00:30:") + b"\n" + french.replace(b"00:00:", b"00:59:")
        evidence = MODULE.evidence(media, 10, 2, mixed)
        assert evidence["english_signal"]
        assert evidence["last_cue_start_s"] == 3541
        assert [row["cues"] for row in evidence["thirds"]] == [2, 1, 1]
        assert [row["english_pairs"] for row in evidence["thirds"]] == [2, 0, 0]
        assert "Bonjour" not in str(evidence)
        broken = MODULE.evidence(media, 10, 2, mixed + b"\n\nmalformed\nare you going to")
        assert broken["cue_error"] and broken["cue_text_sha256"] is None
        assert broken["thirds"] == [] and broken["last_cue_start_s"] is None
        assert broken["diagnostic_timing"]["thirds"] == evidence["thirds"]
        assert broken["diagnostic_timing"]["skipped_blocks"] == 1
        assert "malformed" not in str(broken)
        assert MODULE.evidence(media, 10, 2, b"invalid")["thirds"] == []

        with patch.object(
            MODULE.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout=b"", stderr=b"bad subtitle stream"),
        ):
            try:
                MODULE.inspect_embedded_subtitle(media, 2)
            except ValueError as exc:
                assert "bad subtitle stream" in str(exc)
            else:
                raise AssertionError("failed subtitle extraction must be reported")

        def extract(command, **kwargs):
            assert [command[i + 1] for i, arg in enumerate(command) if arg == "-map"] == ["0:3", "0:7"]
            for dest, data in zip([a for a in command if a.startswith("pipe:")], (french, english)):
                fd = int(dest.split(":")[1])
                assert fd in kwargs["pass_fds"]
                os.write(fd, data)
            return SimpleNamespace(returncode=0, stderr=b"")

        with patch.object(MODULE.subprocess, "run", side_effect=extract) as multi:
            tracks = MODULE.inspect_tracks(media, [3, 7], pass_fds=(), display_path=media)
        assert multi.call_count == 1
        assert [t["stream_index"] for t in tracks] == [3, 7]
        assert tracks[0]["english_word_ratio"] < tracks[1]["english_word_ratio"]
        assert sum(row["english_pairs"] for row in tracks[1]["thirds"]) == 2
        assert all("english_signal" not in t for t in tracks)
        assert MODULE.stream_indices("3,7") == [3, 7]
        assert tracks[1]["srt_sha256"] == hashlib.sha256(english).hexdigest()
        assert tracks[1]["cue_text_sha256"] == moved["cue_text_sha256"]
        assert "story and you" not in str(tracks)
        with patch.object(MODULE.subprocess, "run", return_value=SimpleNamespace(returncode=1, stderr=b"")):
            try:
                MODULE.inspect_tracks(media, [3, 7], pass_fds=(), display_path=media)
            except ValueError as exc:
                assert "extraction failed" in str(exc)
            else:
                raise AssertionError("failed multi-track extraction returned a partial result")
        for invalid in ("2,2", "-1,2", "1,x", ",".join(map(str, range(65)))):
            try:
                MODULE.stream_indices(invalid)
            except ValueError:
                continue
            raise AssertionError(invalid)

        calls = {}

        class FakePinnedPaths:
            def __init__(self, paths):
                calls["pin_paths"] = list(paths)
                self.fd = os.open(media.parent, os.O_RDONLY | os.O_DIRECTORY)
                self.fds = {str(media.parent): self.fd}
                calls["fd"] = self.fd

            def __enter__(self):
                return self

            def resolve(self, target):
                calls["resolve"] = target
                return Path(f"/proc/self/fd/{self.fd}") / media.name

            def recheck(self):
                calls["rechecked"] = True

            def __exit__(self, *_args):
                os.close(self.fd)

        old_preflight = MODULE.preflight
        old_pinned_paths = MODULE.PinnedPaths
        MODULE.preflight = lambda paths, write=False: calls.setdefault(
            "preflight", (list(paths), write),
        )
        MODULE.PinnedPaths = FakePinnedPaths
        output = io.StringIO()
        try:
            with patch.object(
                MODULE.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=english, stderr=b""),
            ) as run, contextlib.redirect_stdout(output):
                result = MODULE.main(["inspect_embedded_subtitle.py", str(media), "2"])
        finally:
            MODULE.preflight = old_preflight
            MODULE.PinnedPaths = old_pinned_paths
        assert result == 0
        response = json.loads(output.getvalue())
        assert response["path"] == str(media)
        assert response["srt_sha256"] == hashlib.sha256(english).hexdigest()
        assert calls["preflight"] == ([media], False)
        assert calls["pin_paths"] == [media] and calls["rechecked"] is True
        assert str(run.call_args.args[0][run.call_args.args[0].index("-i") + 1]).startswith(
            "/proc/self/fd/",
        )
        assert run.call_args.kwargs["pass_fds"] == (calls["fd"],)

        old_preflight = MODULE.preflight
        MODULE.preflight = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("expected one active mount; found 0"),
        )
        try:
            with patch.object(MODULE.subprocess, "run") as run, contextlib.redirect_stderr(io.StringIO()):
                result = MODULE.main(["inspect_embedded_subtitle.py", str(media), "2"])
            assert result == 1 and not run.called
        finally:
            MODULE.preflight = old_preflight

    print("PASS subtitle mapping, language signal, extraction errors, and mount pinning")


def json_text(result: dict[str, object]) -> str:
    return str(result)


if __name__ == "__main__":
    main()

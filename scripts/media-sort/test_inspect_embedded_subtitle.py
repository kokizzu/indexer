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

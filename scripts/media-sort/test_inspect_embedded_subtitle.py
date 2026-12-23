#!/usr/bin/env python3
"""Regression checks for embedded text-subtitle language inspection."""

from pathlib import Path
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

    print("PASS embedded subtitle stream mapping, English signal, foreign sample, and extraction errors")


def json_text(result: dict[str, object]) -> str:
    return str(result)


if __name__ == "__main__":
    main()

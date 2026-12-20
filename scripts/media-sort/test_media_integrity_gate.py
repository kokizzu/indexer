#!/usr/bin/env python3
"""Focused tests for live full-decode progress reporting."""

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile


SCRIPT = Path(__file__).with_name("media_integrity_gate.py")
SPEC = importlib.util.spec_from_file_location("media_integrity_gate_tested", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def main() -> None:
    assert MODULE.format_progress(
        {"out_time_us": "5000000", "speed": "1.5x", "progress": "continue"}, 10
    ) == "50% time=5s speed=1.5x"
    assert MODULE.format_progress({"out_time": "00:00:10.000", "progress": "end"}, 10) == "100% time=10s"
    subtitle_summary = MODULE.subtitle_stream_summary({
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264"},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "tags": {"language": "kor"}},
            {
                "index": 2,
                "codec_type": "subtitle",
                "codec_name": "ass",
                "tags": {"language": "eng", "title": "English"},
                "disposition": {"default": 1, "forced": 0},
            },
            {"index": 3, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "jpn"}},
        ]
    })
    assert len(subtitle_summary["subtitle_streams"]) == 2
    assert [stream["index"] for stream in subtitle_summary["english_subtitle_streams"]] == [2]

    english_title_only = MODULE.subtitle_stream_summary({
        "streams": [{"index": 0, "codec_type": "subtitle", "tags": {"title": "English Forced"}}]
    })
    assert [stream["index"] for stream in english_title_only["english_subtitle_streams"]] == [0]

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        progress = root / "decode.progress"
        stderr_path = root / "decode.log"
        source = root / "sample.mkv"
        source.touch()
        command = [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys,time; "
            "Path(sys.argv[1]).write_text('out_time=00:00:05.000000\\nspeed=2.0x\\nprogress=continue\\n'); "
            "time.sleep(0.2)",
            str(progress),
        ]
        output = io.StringIO()
        with stderr_path.open("w") as stderr, contextlib.redirect_stdout(output):
            result = MODULE.run_ffmpeg_with_progress(
                command,
                stderr,
                progress,
                source,
                10,
                timeout=3,
                report_interval=0,
                poll_interval=0.02,
            )
        assert result.returncode == 0
        assert not progress.exists()
        assert "FULL DECODE PROGRESS 50% time=5s speed=2.0x" in output.getvalue()
        assert str(source) in output.getvalue()

    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "single.mkv"
        source.touch()
        original_verify = MODULE.verify
        MODULE.verify = lambda path: "a" * 64
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                result = MODULE.main([str(SCRIPT), "verify", str(source)])
        finally:
            MODULE.verify = original_verify
        assert result == 0
        assert "FULL DECODE VERIFIED" in output.getvalue()
        assert str(source) in output.getvalue()


if __name__ == "__main__":
    main()

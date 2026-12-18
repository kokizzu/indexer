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


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Show the scheduler state from the running Indexer service's startup log."""

from __future__ import annotations

import re
import subprocess


DISABLED_MARKER = "backup scheduler disabled by BACKUP_SCHEDULER_ENABLED"
ENABLED_MARKER = "backup scheduler started: automatic incremental backup enabled at 05:00"
TIMESTAMP = re.compile(
    r"^(?:(\d{4}-\d{2}-\d{2}T\S+)|([A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}))"
)


def latest_scheduler_status(lines: list[str]) -> tuple[str, str] | None:
    for line in reversed(lines):
        if DISABLED_MARKER in line:
            state = "disabled"
        elif ENABLED_MARKER in line:
            state = "enabled"
        else:
            continue
        match = TIMESTAMP.match(line)
        timestamp = (
            next((value for value in match.groups() if value), "timestamp unavailable")
            if match
            else "timestamp unavailable"
        )
        return timestamp, state
    return None


def report_runtime_status() -> None:
    result = subprocess.run(
        [
            "systemctl",
            "--user",
            "--no-pager",
            "--full",
            "--lines=2000",
            "status",
            "indexer.service",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("could not read recent Indexer service startup records")
    status = latest_scheduler_status((result.stdout + "\n" + result.stderr).splitlines())
    if status is None:
        raise RuntimeError("no backup scheduler startup record found in the latest 2000 Indexer status lines")
    timestamp, state = status
    print(f"Live Indexer backup scheduler: {state} (startup {timestamp}).")


def main() -> None:
    report_runtime_status()


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error

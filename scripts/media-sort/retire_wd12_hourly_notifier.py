#!/usr/bin/env python3
"""Retire only the obsolete hourly WD12 notification units."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys


UNIT = "movie-ops-wd12-hourly"
EXPECTED_TIMER = (
    "[Unit]\nDescription=Hourly WD12 recovery progress\n"
    "[Timer]\nOnCalendar=hourly\nPersistent=true\nAccuracySec=1min\n"
    "[Install]\nWantedBy=timers.target\n"
)
EXPECTED_SERVICE = (
    "[Unit]\nDescription=WD12 recovery progress notification\n\n"
    "[Service]\nType=oneshot\n"
    "WorkingDirectory=%h/go/src/indexer/state/media-sort/legacy-movie-ops\n"
    "ExecStart=/usr/bin/python3 %h/go/src/indexer/state/media-sort/legacy-movie-ops/"
    ".tools/hourly_wd12_recovery.py notify\n"
)


def paths(home: Path) -> tuple[Path, Path, Path]:
    units = home / ".config/systemd/user"
    timer = units / f"{UNIT}.timer"
    service = units / f"{UNIT}.service"
    enabled_link = units / "timers.target.wants" / f"{UNIT}.timer"
    return timer, service, enabled_link


def systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        check=False,
        capture_output=True,
        text=True,
    )


def unit_state(suffix: str, action: str) -> str:
    result = systemctl(action, f"{UNIT}.{suffix}")
    if result.returncode == 0:
        return (result.stdout or result.stderr).strip() or "unknown"
    output = (result.stdout or result.stderr).strip()
    if output in {"inactive", "disabled", "not-found", "unknown"}:
        return output
    return output or f"exit-{result.returncode}"


def validate_units(home: Path) -> tuple[Path, Path, Path]:
    timer, service, enabled_link = paths(home)
    if not timer.is_file() or timer.read_text(encoding="utf-8") != EXPECTED_TIMER:
        raise RuntimeError(f"timer file is absent or has unexpected contents: {timer}")
    if not service.is_file() or service.read_text(encoding="utf-8") != EXPECTED_SERVICE:
        raise RuntimeError(f"service file is absent or has unexpected contents: {service}")
    if not enabled_link.is_symlink():
        raise RuntimeError(f"timer enablement link is absent or is not a symlink: {enabled_link}")
    target = os.readlink(enabled_link)
    if target != str(timer):
        raise RuntimeError(f"timer enablement link has unexpected target: {enabled_link} -> {target}")
    return timer, service, enabled_link


def plan(home: Path) -> None:
    timer, service, enabled_link = validate_units(home)
    timer_state = unit_state("timer", "is-active")
    enabled_state = unit_state("timer", "is-enabled")
    service_state = unit_state("service", "is-active")
    print(f"timer_active={timer_state}")
    print(f"timer_enabled={enabled_state}")
    print(f"notifier_service_active={service_state}")
    print("REMOVE (exact reviewed selection):")
    for path in (enabled_link, timer, service):
        print(f"  {path} ({path.stat().st_size} bytes)")
    print(f"PRESERVE: {home / 'go/src/indexer/state/media-sort/legacy-movie-ops/.tools/hourly_wd12_recovery.py'}")
    print(f"PRESERVE: {home / 'go/src/indexer/state/media-sort/legacy-movie-ops/.tsv'} (all recovery logs/checkpoints)")
    print("PRESERVE: project template deploy/movie-ops-wd12-hourly.service")
    if service_state == "active":
        raise RuntimeError("notifier service is active; let it finish before retiring its unit files")


def retire(home: Path) -> None:
    timer, service, enabled_link = validate_units(home)
    service_state = systemctl("is-active", f"{UNIT}.service")
    service_text = (service_state.stdout or service_state.stderr).strip()
    if service_state.returncode == 0 or service_text == "active":
        raise RuntimeError("notifier service is active; refusing to remove its unit files")
    timer_active = systemctl("is-active", f"{UNIT}.timer").returncode == 0
    timer_enabled = systemctl("is-enabled", f"{UNIT}.timer").returncode == 0
    if timer_active or timer_enabled:
        result = systemctl("disable", "--now", f"{UNIT}.timer")
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip() or "systemctl disable failed")
    service_state = systemctl("is-active", f"{UNIT}.service")
    if service_state.returncode == 0 or (service_state.stdout or service_state.stderr).strip() == "active":
        raise RuntimeError("notifier service started during retirement; unit files retained")
    for path in (enabled_link, timer, service):
        if path.is_symlink() or path.is_file():
            path.unlink()
            print(f"REMOVED {path}")
    result = systemctl("daemon-reload")
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip() or "systemctl daemon-reload failed")


def verify(home: Path) -> None:
    missing = [path for path in paths(home) if path.exists() or path.is_symlink()]
    if missing:
        raise RuntimeError("retirement incomplete; paths remain: " + ", ".join(map(str, missing)))
    for suffix in ("timer", "service"):
        result = systemctl("is-active", f"{UNIT}.{suffix}")
        if result.returncode == 0 or (result.stdout or result.stderr).strip() == "active":
            raise RuntimeError(f"{UNIT}.{suffix} is still active")
    enabled = systemctl("is-enabled", f"{UNIT}.timer")
    if enabled.returncode == 0 or (enabled.stdout or enabled.stderr).strip() == "enabled":
        raise RuntimeError(f"{UNIT}.timer is still enabled")
    print("VERIFIED timer and installed notifier unit are absent and inactive")


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in {"plan", "retire", "verify"}:
        print("usage: retire_wd12_hourly_notifier.py plan|retire|verify", file=sys.stderr)
        return 2
    try:
        home = Path.home()
        {"plan": plan, "retire": retire, "verify": verify}[argv[1]](home)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

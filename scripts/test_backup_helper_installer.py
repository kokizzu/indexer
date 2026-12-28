#!/usr/bin/env python3
"""Exercise backup helper install and rollback in a private fake root."""

from __future__ import annotations

import re
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "scripts" / "install-backup-sudoers.sh"


def install_result(root: Path, project: Path, binary: Path, *extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "sh",
            str(INSTALLER),
            "--root",
            str(root),
            "--project-dir",
            str(project),
            "--user",
            "fixture-user",
            *extra,
            str(binary),
        ],
        cwd=REPO,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def run_install(root: Path, project: Path, binary: Path, *extra: str) -> str:
    result = install_result(root, project, binary, *extra)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SystemExit(f"installer fixture failed with status {result.returncode}: {detail}")
    return result.stdout


def main() -> None:
    if shutil.which("visudo") is None:
        raise SystemExit("visudo is required for the backup helper installer test")

    with tempfile.TemporaryDirectory(prefix="indexer-helper-install-test-") as tmp:
        root = Path(tmp) / "root"
        project = Path(tmp) / "project"
        binary = Path(tmp) / "new-helper"
        project.mkdir(mode=0o700)
        binary.write_text('#!/bin/sh\nprintf "%s" "$3"\n')
        binary.chmod(0o700)

        targets = {
            "wrapper": root / "usr/local/sbin/indexer-backup-sudo-helper",
            "binary": root / "usr/local/lib/indexer/indexer-backup-helper",
            "sudoers": root / "etc/sudoers.d/indexer-backup-helper",
        }
        old = {
            "wrapper": (b"old wrapper fixture\n", 0o751),
            "binary": (b"old binary fixture\n", 0o711),
            "sudoers": (b"old sudoers fixture\n", 0o440),
        }
        for name, target in targets.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(old[name][0])
            target.chmod(old[name][1])

        output = run_install(root, project, binary)
        match = re.search(r"rollback-id=([A-Za-z0-9_-]+)", output)
        if match is None:
            raise SystemExit("installer did not return a rollback id")
        rollback_id = match.group(1)
        rollback_dir = root / "var/lib/indexer-backup-helper/rollback" / rollback_id
        if rollback_dir.stat().st_mode & 0o777 != 0o700:
            raise SystemExit("rollback snapshot directory mode is not 0700")
        if not all((rollback_dir / name).is_file() for name in ("wrapper", "binary", "sudoers", "manifest")):
            raise SystemExit("rollback snapshot does not contain every original helper file")

        for name, target in targets.items():
            if not target.is_file():
                raise SystemExit(f"installer did not publish fixture {name}")
        if targets["binary"].read_bytes() != binary.read_bytes():
            raise SystemExit("installer did not publish the compiled helper fixture")
        payload = '{"sourceId":"0123456789abcdef01234567"}'
        for args, expected in [([], "{}"), ([""], "{}"), ([payload], payload)]:
            actual = subprocess.check_output(
                [targets["wrapper"], "backup-helper", "backup/archive-stream", *args], text=True
            )
            if actual != expected:
                raise SystemExit(f"wrapper changed archive request: {actual!r} != {expected!r}")
        expected_modes = {"wrapper": 0o755, "binary": 0o755, "sudoers": 0o440}
        for name, target in targets.items():
            if target.stat().st_mode & 0o777 != expected_modes[name]:
                raise SystemExit(f"installed fixture {name} mode is wrong")
        sudoers_check = subprocess.run(
            ["visudo", "-cf", str(targets["sudoers"])],
            check=False,
            capture_output=True,
            text=True,
        )
        if sudoers_check.returncode != 0:
            raise SystemExit("installed fixture sudoers failed visudo validation")

        subprocess.run(
            ["sh", str(INSTALLER), "--root", str(root), "--rollback", rollback_id],
            cwd=REPO,
            check=True,
            capture_output=True,
            text=True,
        )
        for name, target in targets.items():
            expected_bytes, expected_mode = old[name]
            if target.read_bytes() != expected_bytes:
                raise SystemExit(f"rollback did not restore fixture {name} contents")
            if target.stat().st_mode & 0o777 != expected_mode:
                raise SystemExit(f"rollback did not restore fixture {name} mode")

        # A missing pre-install file must remain absent after rollback.
        root2 = Path(tmp) / "root-missing-binary"
        project2 = Path(tmp) / "project-missing-binary"
        project2.mkdir(mode=0o700)
        for name in ("wrapper", "sudoers"):
            target = root2 / targets[name].relative_to(root)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(old[name][0])
            target.chmod(old[name][1])
        output = run_install(root2, project2, binary)
        match = re.search(r"rollback-id=([A-Za-z0-9_-]+)", output)
        if match is None:
            raise SystemExit("installer did not return a second rollback id")
        subprocess.run(
            ["sh", str(INSTALLER), "--root", str(root2), "--rollback", match.group(1)],
            cwd=REPO,
            check=True,
            capture_output=True,
            text=True,
        )
        missing_binary = root2 / targets["binary"].relative_to(root)
        if missing_binary.exists() or missing_binary.is_symlink():
            raise SystemExit("rollback did not remove the newly installed fixture binary")

        # A failed second replacement must restore the already replaced binary.
        root3 = Path(tmp) / "root-auto-rollback"
        project3 = Path(tmp) / "project-auto-rollback"
        project3.mkdir(mode=0o700)
        targets3 = {name: root3 / target.relative_to(root) for name, target in targets.items()}
        for name, target in targets3.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(old[name][0])
            target.chmod(old[name][1])
        fakebin = Path(tmp) / "fakebin"
        fakebin.mkdir(mode=0o700)
        move_shim = fakebin / "mv"
        move_shim.write_text(
            "#!/bin/sh\n"
            "case \"${3:-}\" in\n"
            "  */indexer-backup-sudo-helper)\n"
            "    case \"${2:-}\" in *.stage.*) exit 71 ;; esac\n"
            "    ;;\n"
            "esac\n"
            "exec /usr/bin/mv \"$@\"\n",
            encoding="utf-8",
        )
        move_shim.chmod(0o700)
        failing_env = dict(os.environ)
        failing_env["PATH"] = f"{fakebin}:{failing_env.get('PATH', '')}"
        failed = install_result(root3, project3, binary, env=failing_env)
        if failed.returncode == 0:
            raise SystemExit("injected publish failure unexpectedly succeeded")
        if "automatic rollback restored rollback-id=" not in failed.stderr:
            raise SystemExit("installer did not report its automatic rollback")
        for name, target in targets3.items():
            expected_bytes, expected_mode = old[name]
            if target.read_bytes() != expected_bytes or target.stat().st_mode & 0o777 != expected_mode:
                raise SystemExit(f"automatic rollback did not restore fixture {name}")

    print("backup helper install and rollback fixture passed")


if __name__ == "__main__":
    main()

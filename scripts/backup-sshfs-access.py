#!/usr/bin/env python3
"""Configure root access for Indexer's one SSHFS backup destination."""

from __future__ import annotations

import datetime
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


MOUNT = Path("/media/kyz/sshflashtor")
BACKUP = MOUNT / "popos-backup"
MIGRATION_SOURCE_MOUNT = Path("/media/kyz/sshglashtor")
FSTAB = Path("/etc/fstab")
FUSE_CONF = Path("/etc/fuse.conf")
ROLLBACK_ROOT = Path("/var/lib/indexer/backup-sshfs-access")
AUTOMOUNT_UNIT = "media-kyz-sshflashtor.automount"
MOUNT_UNIT = "media-kyz-sshflashtor.mount"


def active_fstab_entry(text: str) -> tuple[list[str], int]:
    matches = []
    for index, line in enumerate(text.splitlines()):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = line.split()
        if len(fields) >= 6 and fields[1] == str(MOUNT) and fields[2] == "fuse.sshfs":
            matches.append((fields, index))
    if len(matches) != 1:
        raise RuntimeError(f"expected one active SSHFS fstab entry for {MOUNT}, found {len(matches)}")
    return matches[0]


def configure_fstab(text: str) -> tuple[str, bool]:
    fields, line_index = active_fstab_entry(text)
    options = fields[3].split(",")
    if "allow_other" in options:
        raise RuntimeError(f"{MOUNT} has allow_other; allow_root and allow_other cannot be combined")
    if "allow_root" in options:
        return text, False
    fields[3] = ",".join([*options, "allow_root"])
    lines = text.splitlines(keepends=True)
    newline = "\n" if lines[line_index].endswith("\n") else ""
    lines[line_index] = "\t".join(fields) + newline
    return "".join(lines), True


def configure_fuse_conf(text: str) -> tuple[str, bool]:
    for line in text.splitlines():
        if line.partition("#")[0].strip() == "user_allow_other":
            return text, False
    separator = "" if not text or text.endswith("\n") else "\n"
    return text + separator + "user_allow_other\n", True


def atomic_replace(path: Path, content: bytes) -> None:
    original = path.stat()
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.indexer-", dir=path.parent)
    try:
        os.fchmod(fd, stat.S_IMODE(original.st_mode))
        os.fchown(fd, original.st_uid, original.st_gid)
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def save_rollback(files: dict[Path, bytes]) -> Path:
    if ROLLBACK_ROOT.exists():
        metadata = ROLLBACK_ROOT.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0:
            raise RuntimeError(f"rollback path must be a root-owned directory: {ROLLBACK_ROOT}")
    else:
        ROLLBACK_ROOT.mkdir(mode=0o700, parents=True)
    os.chmod(ROLLBACK_ROOT, 0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = ROLLBACK_ROOT / stamp
    suffix = 1
    while directory.exists():
        directory = ROLLBACK_ROOT / f"{stamp}-{suffix}"
        suffix += 1
    directory.mkdir(mode=0o700)
    for source, data in files.items():
        target = directory / source.name.removeprefix("/").replace("/", "_")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    return directory


def require_root() -> None:
    if os.geteuid() != 0:
        raise RuntimeError("this stage needs root; run its backup-sshfs-access Make target")


def read_config() -> tuple[str, str]:
    return FSTAB.read_text(), FUSE_CONF.read_text()


def backup_visibility() -> str:
    try:
        if not BACKUP.is_dir():
            return "no"
        with os.scandir(BACKUP) as entries:
            next(entries, None)
    except PermissionError:
        return "no (permission denied before allow_root is enabled)"
    return "yes"


def plan() -> tuple[str, str, bool, bool]:
    fstab, fuse_conf = read_config()
    new_fstab, fstab_changed = configure_fstab(fstab)
    new_fuse_conf, fuse_changed = configure_fuse_conf(fuse_conf)
    print(f"Mount: {MOUNT}")
    print(f"allow_root in fstab: {'already set' if not fstab_changed else 'will be added'}")
    print(f"user_allow_other in fuse.conf: {'already enabled' if not fuse_changed else 'will be enabled'}")
    print(f"Destination list access from this process: {backup_visibility()}")
    return new_fstab, new_fuse_conf, fstab_changed, fuse_changed


def configure() -> None:
    require_root()
    new_fstab, new_fuse_conf, fstab_changed, fuse_changed = plan()
    if not fstab_changed and not fuse_changed:
        print("Configuration already set; no files changed.")
        return
    originals = {FSTAB: FSTAB.read_bytes(), FUSE_CONF: FUSE_CONF.read_bytes()}
    rollback = save_rollback(originals)
    try:
        if fstab_changed:
            atomic_replace(FSTAB, new_fstab.encode())
        if fuse_changed:
            atomic_replace(FUSE_CONF, new_fuse_conf.encode())
    except Exception:
        for path, content in originals.items():
            atomic_replace(path, content)
        raise
    print(f"Updated system configuration. Root-only rollback copies: {rollback}")


def process_users(mount: Path = MOUNT, proc_root: Path = Path("/proc")) -> list[tuple[str, str]]:
    users = set()
    mount_text = str(mount)
    for process in proc_root.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            command = (process / "comm").read_text().strip()
        except OSError:
            continue
        descriptors = [process / "cwd", process / "root", process / "exe"]
        try:
            descriptors.extend((process / "fd").iterdir())
        except OSError:
            pass
        for descriptor in descriptors:
            try:
                path = str(descriptor.readlink()).removesuffix(" (deleted)")
            except OSError:
                continue
            if path == mount_text or path.startswith(mount_text + "/"):
                users.add((process.name, command))
                break
    return sorted(users)


def report_mount_users() -> None:
    for mount in (MOUNT, MIGRATION_SOURCE_MOUNT):
        users = process_users(mount)
        if not users:
            print(f"{mount}: no open-file users")
            continue
        print(f"{mount}: {len(users)} open-file user(s)")
        for pid, command in users:
            print(f"  PID {pid}: {command}")


def run_quietly(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def sanitize_diagnostic(text: str) -> str:
    text = re.sub(r"\b[\w.-]+@[\w.-]+\b", "<remote>", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<address>", text)
    return re.sub(r"/home/[^/\s]+(?:/[^\s,;]*)?", "<home-path>", text)


def diagnose_unit(unit: str) -> None:
    print(f"{unit}:")
    fields = ("LoadState", "ActiveState", "SubState", "Result", "ExecMainCode", "ExecMainStatus", "StatusText")
    result = run_quietly(["systemctl", "show", unit, "--no-pager", *[f"--property={field}" for field in fields]])
    if result.returncode:
        print(f"  status query failed ({result.returncode})")
    else:
        for line in result.stdout.splitlines():
            if line:
                print(" ", sanitize_diagnostic(line))
    journal = run_quietly(["journalctl", "--no-pager", "--boot", "--unit", unit, "--lines=40", "--output=cat"])
    if journal.returncode:
        print(f"  recent journal unavailable ({journal.returncode})")
        return
    relevant = [
        sanitize_diagnostic(line)
        for line in journal.stdout.splitlines()
        if re.search(r"(?i)(fail|error|denied|permission|sshfs|fuse|mount|exit|refus|timeout|connection|not found)", line)
    ]
    if not relevant:
        print("  no recent failure-related journal lines")
    for line in relevant[-12:]:
        print("  " + line[:500])


def diagnose() -> None:
    diagnose_unit(MOUNT_UNIT)
    diagnose_unit(AUTOMOUNT_UNIT)


def mount_info() -> tuple[str, str]:
    result = run_quietly(["findmnt", "--kernel", "--noheadings", "--mountpoint", str(MOUNT), "--output", "FSTYPE,OPTIONS"])
    if result.returncode:
        raise RuntimeError(f"{MOUNT} is not mounted; findmnt returned {result.returncode}")
    fields = result.stdout.split(maxsplit=1)
    if not fields or fields[0] != "fuse.sshfs":
        raise RuntimeError(f"{MOUNT} is mounted with an unexpected filesystem type")
    return fields[0], fields[1] if len(fields) == 2 else ""


def remount() -> None:
    require_root()
    fstab, fuse_conf = read_config()
    fields, _ = active_fstab_entry(fstab)
    if "allow_root" not in fields[3].split(","):
        raise RuntimeError("allow_root is not configured in the SSHFS fstab entry")
    if not any(line.partition("#")[0].strip() == "user_allow_other" for line in fuse_conf.splitlines()):
        raise RuntimeError("user_allow_other is not enabled in /etc/fuse.conf")
    mount_info()
    users = process_users()
    if users:
        summaries = ", ".join(f"{command} (PID {pid})" for pid, command in users)
        raise RuntimeError(f"mount is in use; close these processes before remounting: {summaries}")
    for unit in (AUTOMOUNT_UNIT, MOUNT_UNIT):
        result = run_quietly(["systemctl", "stop", unit])
        if result.returncode:
            raise RuntimeError(f"could not stop {unit}; systemctl returned {result.returncode}")
    for args, label in (
        (["systemctl", "daemon-reload"], "reload systemd units"),
        (["systemctl", "start", AUTOMOUNT_UNIT], "start the automount"),
        (["systemctl", "start", MOUNT_UNIT], "mount SSHFS with the new option"),
    ):
        result = run_quietly(args)
        if result.returncode:
            raise RuntimeError(f"could not {label}; systemctl returned {result.returncode}")
    mount_info()
    verify_root()
    print(f"Remounted {MOUNT} with allow_root.")


def verify_root() -> None:
    require_root()
    mount_info()
    fstab, _ = read_config()
    fields, _ = active_fstab_entry(fstab)
    if "allow_root" not in fields[3].split(","):
        raise RuntimeError("mounted SSHFS configuration does not include allow_root")
    if not BACKUP.is_dir():
        raise RuntimeError(f"root cannot access the backup directory: {BACKUP}")
    with os.scandir(BACKUP) as entries:
        next(entries, None)
    print(f"Root can access {MOUNT}; allow_root is active.")


def verify_user() -> None:
    if os.geteuid() == 0:
        raise RuntimeError("run this stage as the mounting user, without sudo")
    if not BACKUP.is_dir():
        raise RuntimeError(f"the mounting user cannot access the backup directory: {BACKUP}")
    with os.scandir(BACKUP) as entries:
        next(entries, None)
    print(f"The mounting user can access {MOUNT}.")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: backup-sshfs-access.py plan|configure|remount|verify-root|verify-user|diagnose|users")
    mode = sys.argv[1]
    if mode == "plan":
        plan()
    elif mode == "configure":
        configure()
    elif mode == "remount":
        remount()
    elif mode == "verify-root":
        verify_root()
    elif mode == "verify-user":
        verify_user()
    elif mode == "diagnose":
        diagnose()
    elif mode == "users":
        report_mount_users()
    else:
        raise SystemExit("unknown mode")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from error

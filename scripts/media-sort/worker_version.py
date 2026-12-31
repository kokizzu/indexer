"""Report the running Indexer build without dumping build flags or service logs."""
import json
import subprocess


def command(*args):
    return subprocess.check_output(args, text=True, timeout=15).strip("\n")


def main_pid():
    pid = command("systemctl", "--user", "show", "indexer.service", "-p", "MainPID", "--value")
    if not pid.isdecimal() or int(pid) == 0:
        raise ValueError("Indexer is not running")
    return pid


def inspect():
    pid = main_pid()
    binary = f"/proc/{pid}/exe"
    metadata = command("go", "version", "-m", binary).splitlines()
    if "\tpath\tindexer" not in metadata:
        raise ValueError("unexpected Go executable")
    vcs = dict(line.split("\t")[-1].split("=", 1) for line in metadata
               if line.startswith("\tbuild\tvcs.") and "=" in line)
    # A linked reader is necessary, not proof that a queue has dispatched.
    try:
        symbols = command("go", "tool", "nm", binary)
    except subprocess.CalledProcessError:
        symbols = ""
    linked = None
    if "indexer/mediaops.(*Store)." in symbols:
        linked = "indexer/mediaops.(*Store).IntegrityPriorities" in symbols
    if main_pid() != pid:
        raise ValueError("service changed during inspection")
    return dict(pid=int(pid), revision=vcs.get("vcs.revision"),
                modified={"true": True, "false": False}.get(vcs.get("vcs.modified")),
                priorityReaderLinked=linked)


if __name__ == "__main__":
    print(json.dumps(inspect()))

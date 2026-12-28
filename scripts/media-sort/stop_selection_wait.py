"""Stop only a reviewed queue-selected helper; never signal qB itself."""
import os
from pathlib import Path
import signal
import sys


def main(action):
    pid = int(os.environ["QBT_SELECTION_PID"])
    job = str(int(os.environ["QBT_SEARCH_ID"]))
    fd = os.pidfd_open(pid)
    try:
        proc = Path("/proc") / str(pid)
        root = Path(__file__).resolve().parents[2]
        argv = (proc / "cmdline").read_bytes().rstrip(b"\0").decode().split("\0")
        if (proc.stat().st_uid != os.getuid() or (proc / "cwd").resolve() != root
                or (proc / "exe").resolve() != Path(sys.executable).resolve()
                or len(argv) != 9 or argv[:5] != ["python3", "-u", "scripts/media-sort/qbt_search_queue.py",
                                                   "queue-selected", job]):
            raise SystemExit("not the reviewed selection worker")
        print(pid, argv)
        if action == "stop":
            signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)


if __name__ == "__main__":
    main(sys.argv[1])

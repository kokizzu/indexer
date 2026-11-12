"""Repeatable repository checks for mandatory backup exclusions."""
import subprocess
import sys
import difflib
import os
import tempfile


def run(*args):
    subprocess.run(args, check=True)


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def verify_primary():
    assert output("git", "remote", "get-url", "origin") == "git@github.com:kokizzu/indexer.git"
    assert output("git", "branch", "--show-current") == "master"
    assert output("git", "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/master"
    assert "ref: refs/heads/master\tHEAD" in output("git", "ls-remote", "--symref", "origin", "HEAD")


if sys.argv[1] == "status":
    run("git", "status", "--short")
    run("git", "remote", "-v")
    run("git", "branch", "--show-current")
    run("git", "diff", "--", "Makefile", "domain/backup_test.go")
    run("git", "ls-remote", "--symref", "origin", "HEAD")
elif sys.argv[1] == "test":
    run("gofmt", "-w", "domain/backup_git_test.go", "domain/backup.go")
    run("go", "test", "./domain", "-run", "TestBackup", "-count=1")
elif sys.argv[1] == "test-all":
    with tempfile.TemporaryDirectory(prefix="indexer-backup-test-") as cache:
        subprocess.run(["go", "test", "./..."], env={**os.environ, "GOCACHE": cache}, check=True)
elif sys.argv[1] == "stage":
    verify_primary()
    staged = set(output("git", "diff", "--cached", "--name-only").splitlines())
    expected = {"Makefile", "domain/backup.go", "domain/backup_git_test.go", "make/backup-git.mk", "scripts/backup-git-check.py"}
    assert staged <= expected, "preserve unrelated staged changes"
    run("git", "log", "--oneline", "@{upstream}..HEAD")
    original = subprocess.check_output(["git", "show", "HEAD:Makefile"], text=True)
    updated = original if "include make/backup-git.mk" in original else original + "\ninclude make/backup-git.mk\n"
    patch = "".join(difflib.unified_diff(original.splitlines(True), updated.splitlines(True), fromfile="a/Makefile", tofile="b/Makefile"))
    if not staged and patch:
        subprocess.run(["git", "apply", "--cached"], input=patch, text=True, check=True)
    run("git", "add", "--", "domain/backup.go", "domain/backup_git_test.go", "make/backup-git.mk", "scripts/backup-git-check.py")
    run("git", "diff", "--cached", "--check")
    run("git", "diff", "--cached")
elif sys.argv[1] == "publish":
    verify_primary()
    expected = {"Makefile", "domain/backup.go", "domain/backup_git_test.go", "make/backup-git.mk", "scripts/backup-git-check.py"}
    staged = set(output("git", "diff", "--cached", "--name-only").splitlines())
    assert staged and staged <= expected
    run("git", "diff", "--cached", "--check")
    run("git", "commit", "-m", "Exclude Firefox default-release profile from backups")
    run("git", "push", "origin", "master")
    run("git", "status", "--short")
    run("git", "log", "-1", "--oneline")
else:
    raise SystemExit("expected status, test, test-all, stage or publish")

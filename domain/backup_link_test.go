package domain

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"indexer/conf"
)

func TestBackupOmitsLinkTimes(t *testing.T) {
	real, err := exec.LookPath("rsync")
	if err != nil {
		t.Skip("rsync not installed")
	}
	root := t.TempDir()
	source := filepath.Join(root, "src")
	target := filepath.Join(root, "dst")
	if err := os.Mkdir(source, 0755); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(source, "link")
	if err := os.Symlink("missing", link); err != nil {
		t.Fatal(err)
	}
	// Local filesystems accept link timestamps, so check the SSHFS option explicitly.
	const wrapper = `#!/bin/sh
case " $* " in
  *" --omit-link-times "*) exec "$REAL_RSYNC" "$@" ;;
  *) echo "missing --omit-link-times" >&2; exit 1 ;;
esac
`
	if err := os.WriteFile(filepath.Join(root, "rsync"), []byte(wrapper), 0755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("REAL_RSYNC", real)
	t.Setenv("PATH", root+":"+os.Getenv("PATH"))
	d := New(conf.Config{BackupSources: []string{source}, BackupTarget: target})
	if _, err := d.BackupRun(); err != nil {
		t.Fatal(err)
	}
	if got, err := os.Readlink(backupTargetPath(target, link)); err != nil || got != "missing" {
		t.Fatalf("link target %q, error %v", got, err)
	}
}

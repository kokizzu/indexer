//go:build linux

package domain

import (
	"net"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"indexer/conf"
)

func TestBackupSkipsIPC(t *testing.T) {
	source, target := t.TempDir(), t.TempDir()
	socket := filepath.Join(source, "ipc-socket")
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	pipe := filepath.Join(source, ".ipc_pipe.2801165")
	if err := syscall.Mkfifo(pipe, 0600); err != nil {
		t.Fatal(err)
	}
	regular := filepath.Join(source, "regular.sock")
	if err := os.WriteFile(regular, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{BackupSources: []string{source}, BackupTarget: target})
	if _, err := d.BackupRun(); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{socket, pipe} {
		if _, err := os.Lstat(backupTargetPath(target, path)); !os.IsNotExist(err) {
			t.Errorf("expected %s to be absent, got %v", path, err)
		}
	}
	if data, err := os.ReadFile(backupTargetPath(target, regular)); err != nil || string(data) != "keep" {
		t.Errorf("regular file missing or changed: %v", err)
	}
}

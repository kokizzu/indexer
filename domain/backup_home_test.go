package domain

import (
	"archive/tar"
	"bytes"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"indexer/conf"
)

func TestBackupArchiveHomeGroup(t *testing.T) {
	home, err := os.UserHomeDir()
	if err != nil || archiveHome(filepath.Join(home, "fixture")) != home {
		t.Skip("requires a writable /home account")
	}
	t.Setenv("TMPDIR", home)
	root := t.TempDir()
	a, b, big := filepath.Join(root, "a"), filepath.Join(root, "b"), filepath.Join(root, "big")
	for _, path := range []string{a, b, big} {
		if err := os.WriteFile(path, []byte("data"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Truncate(big, separateArchiveBytes); err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{BackupSources: []string{b, big, a}})
	m, err := d.backupArchiveManifest()
	if err != nil || len(m.Sources) != 2 || m.Sources[0].ID != backupArchiveSourceID(big) {
		t.Fatalf("group boundary: %v, %d", err, len(m.Sources))
	}
	s := m.Sources[1]
	if s.Files != 2 || s.SourceBytes != 8 || !strings.HasSuffix(s.ArchivePrefix, "__--"+s.ID[:12]) {
		t.Fatal("incorrect group metadata")
	}
	var compressed bytes.Buffer
	if err := d.streamBackupArchive(s.ID, &compressed); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("zstd", "-dc")
	cmd.Stdin = &compressed
	raw, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	tr := tar.NewReader(bytes.NewReader(raw))
	for _, path := range []string{a, b} {
		h, err := tr.Next()
		if err != nil || h.Name != strings.TrimPrefix(path, "/") {
			t.Fatal("missing grouped entry")
		}
	}
	if _, err := tr.Next(); err != io.EOF {
		t.Fatal("extra grouped entry")
	}
	if err := os.Truncate(b, separateArchiveBytes); err != nil {
		t.Fatal(err)
	}
	if err := d.streamBackupArchive(s.ID, io.Discard); err == nil {
		t.Fatal("accepted stale membership")
	}
}

func TestBackupArchiveStagesRecentLargeFile(t *testing.T) {
	root := t.TempDir()
	t.Setenv("TMPDIR", root)
	path := filepath.Join(root, "recent")
	if err := os.WriteFile(path, []byte("abc"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Truncate(path, 9<<20); err != nil {
		t.Fatal(err)
	}
	r, info, closeReader, err := backupFileReader(path, new(bytes.Buffer), openBackupFile)
	if err != nil {
		t.Fatal(err)
	}
	defer closeReader()
	if err := os.Truncate(path, 0); err != nil {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(root)
	if err != nil || len(entries) != 1 {
		t.Fatal("visible staging file")
	}
	if n, err := io.Copy(io.Discard, r); err != nil || n != info.Size() || n != 9<<20 {
		t.Fatal("staged contents changed")
	}
}

func TestBackupArchiveRetriesBeforeHeader(t *testing.T) {
	path := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(path, []byte("fresh"), 0600); err != nil {
		t.Fatal(err)
	}
	calls := 0
	r, info, closeReader, err := backupFileReader(path, new(bytes.Buffer), func(p string) (*os.File, error) {
		calls++
		if calls == 1 {
			return nil, os.ErrNotExist
		}
		return openBackupFile(p)
	})
	if err != nil {
		t.Fatal(err)
	}
	defer closeReader()
	if err := os.WriteFile(path, []byte("updated"), 0600); err != nil {
		t.Fatal(err)
	}
	got, err := io.ReadAll(r)
	if err != nil || string(got) != "fresh" || info.Size() != 5 || calls != 2 {
		t.Fatal("did not capture stable bytes before emitting header")
	}
}

package domain

import (
	"archive/tar"
	"bytes"
	"database/sql"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"indexer/conf"
	_ "modernc.org/sqlite"
)

func TestBackupArchiveSQLiteConfig(t *testing.T) {
	file := filepath.Join(t.TempDir(), "selection.json")
	if selection, err := LoadBackupSQLiteSources(file); err != nil || len(selection) != 0 {
		t.Fatal("missing configuration")
	}
	for _, invalid := range []string{"null", `["relative"]`, `["/a","/a"]`, `["/a/*"]`} {
		if err := os.WriteFile(file, []byte(invalid), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadBackupSQLiteSources(file); err == nil {
			t.Fatal("accepted", invalid)
		}
	}
	if err := os.WriteFile(file, []byte(`["/data/live.db"]`), 0600); err != nil {
		t.Fatal(err)
	}
	if selection, err := LoadBackupSQLiteSources(file); err != nil || !selection["/data/live.db"] {
		t.Fatal("invalid selection")
	}
}

func TestBackupArchiveSQLiteOnline(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "live database.sqlite")
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	db.SetMaxOpenConns(1)
	if _, err = db.Exec("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0; CREATE TABLE items(n); INSERT INTO items VALUES (42)"); err != nil {
		t.Fatal(err)
	}
	if fi, err := os.Stat(path + "-wal"); err != nil || fi.Size() == 0 {
		t.Fatal("fixture needs committed WAL")
	}
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if _, err = tx.Exec("INSERT INTO items VALUES (99)"); err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{BackupSources: []string{root}, BackupSQLiteSources: map[string]bool{path: true}})
	var packed bytes.Buffer
	if err := d.streamBackupArchive(backupArchiveSourceID(root), &packed); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("zstd", "-dc")
	cmd.Stdin = &packed
	raw, err := cmd.Output()
	if err != nil {
		t.Fatal(err)
	}
	tr := tar.NewReader(bytes.NewReader(raw))
	restore := filepath.Join(t.TempDir(), "restore.sqlite")
	for {
		h, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		if h.Typeflag == tar.TypeDir {
			continue
		}
		if h.Name != strings.TrimPrefix(path, "/") {
			t.Fatal("unexpected raw sidecar in backup")
		}
		data, err := io.ReadAll(tr)
		if err != nil {
			t.Fatal(err)
		}
		if err = os.WriteFile(restore, data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	recovered, err := sql.Open("sqlite", restore)
	if err != nil {
		t.Fatal(err)
	}
	defer recovered.Close()
	var value int
	if err = recovered.QueryRow("SELECT SUM(n) FROM items").Scan(&value); err != nil || value != 42 {
		t.Fatalf("restore: %v sum %d", err, value)
	}
	var integrity string
	if err = recovered.QueryRow("PRAGMA integrity_check").Scan(&integrity); err != nil || integrity != "ok" {
		t.Fatal("bad snapshot")
	}
}

func TestBackupArchiveSQLiteRejectsInvalid(t *testing.T) {
	path := filepath.Join(t.TempDir(), "broken.sqlite")
	if err := os.WriteFile(path, []byte("invalid database"), 0600); err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{BackupSources: []string{path}, BackupSQLiteSources: map[string]bool{path: true}})
	if err := d.streamBackupArchive(backupArchiveSourceID(path), io.Discard); err == nil {
		t.Fatal("copied unreadable database as raw file")
	}
}

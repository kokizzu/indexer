package domain

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

// LoadBackupSQLiteSources selects the read method only. It cannot add
// paths outside the configured source walk or override an exclusion.
func LoadBackupSQLiteSources(path string) (map[string]bool, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var names []string
	if err := json.Unmarshal(data, &names); err != nil {
		return nil, err
	}
	if names == nil {
		return nil, errors.New("expected a JSON array of SQLite paths")
	}
	result := make(map[string]bool)
	for _, name := range names {
		if !filepath.IsAbs(name) || name != filepath.Clean(name) || strings.ContainsAny(name, "*?[\x00") || result[name] {
			return nil, errors.New("expected unique absolute SQLite paths")
		}
		result[name] = true
	}
	return result, nil
}

func (d *Domain) archiveExcludes() []string {
	excludes := backupExcludes(d.Cfg.ExcludeSources)
	for name := range d.Cfg.BackupSQLiteSources {
		for _, suffix := range []string{"-wal", "-shm", "-journal"} {
			excludes = append(excludes, name+suffix)
		}
	}
	return excludes
}

func backupSQLiteReader(path string, info os.FileInfo) (io.Reader, os.FileInfo, func(), error) {
	owner, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return nil, nil, nil, errors.New("SQLite owner unavailable")
	}
	dir, err := os.MkdirTemp("", ".indexer-sqlite-*")
	if err != nil {
		return nil, nil, nil, errors.New("SQLite staging unavailable")
	}
	defer os.RemoveAll(dir)
	var cred *syscall.Credential
	if os.Geteuid() == 0 {
		if err := os.Chown(dir, int(owner.Uid), int(owner.Gid)); err != nil {
			return nil, nil, nil, errors.New("SQLite staging ownership failed")
		}
		cred = &syscall.Credential{Uid: owner.Uid, Gid: owner.Gid}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Hour)
	defer cancel()
	run := func(db string, args ...string) ([]byte, error) {
		cmd := exec.CommandContext(ctx, "/usr/bin/sqlite3", append([]string{"-batch", "-bail", "-init", "/dev/null", "-nofollow", "-readonly", db}, args...)...)
		cmd.Dir = dir
		cmd.Env = []string{"HOME=" + dir, "TMPDIR=" + dir, "PATH=/usr/bin:/bin"}
		cmd.SysProcAttr = &syscall.SysProcAttr{Credential: cred}
		return cmd.Output()
	}
	// Hold one read transaction so new commits do not restart the backup.
	if _, err := run(path, ".timeout 10000", "BEGIN; SELECT count(*) FROM sqlite_schema;", ".backup snapshot", "ROLLBACK;"); err != nil {
		return nil, nil, nil, errors.New("SQLite online backup failed")
	}
	check, err := run("snapshot", "PRAGMA quick_check(1);")
	if err != nil || !bytes.Equal(bytes.TrimSpace(check), []byte("ok")) {
		return nil, nil, nil, errors.New("SQLite snapshot check failed")
	}
	file, err := openBackupFile(filepath.Join(dir, "snapshot"))
	if err != nil {
		return nil, nil, nil, errors.New("SQLite snapshot unavailable")
	}
	fi, err := file.Stat()
	if err != nil || !fi.Mode().IsRegular() || fi.Size() == 0 || fi.Sys().(*syscall.Stat_t).Uid != owner.Uid {
		file.Close()
		return nil, nil, nil, errors.New("invalid SQLite snapshot")
	}
	return file, capturedInfo{info, fi.Size()}, func() { file.Close() }, nil
}

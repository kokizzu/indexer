package domain

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"indexer/conf"
)

func TestBackupAlwaysExcludesGitMetadataAndCoreDumps(t *testing.T) {
	base := t.TempDir()
	source := filepath.Join(base, "source")
	target := filepath.Join(base, "target")
	keep := []string{"main.go", ".gitignore", ".github/workflows/test.yml", "nested/not.git/data", "core.go", "library/core/data"}
	omit := []string{".git/config", "nested/repo/.git/objects/data", "worktree/.git", "core", "nested/core", "library/core/core"}
	for _, rel := range append(append([]string{}, keep...), omit...) {
		path := filepath.Join(source, rel)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("data"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	dom := New(conf.Config{Password: "test", BackupSources: []string{source}, BackupTarget: target})
	estimate, err := dom.BackupEstimate(0)
	if err != nil {
		t.Fatal(err)
	}
	if estimate.SourceSize != int64(len(keep)*4) {
		t.Errorf("source size=%d, want %d (Git metadata and core dumps must be excluded)", estimate.SourceSize, len(keep)*4)
	}
	if _, err := exec.LookPath("rsync"); err != nil {
		t.Fatal("rsync required for backup exclusion verification")
	}
	if _, err := dom.BackupRun(); err != nil {
		t.Fatal(err)
	}
	for _, rel := range keep {
		if _, err := os.Stat(backupTargetPath(target, filepath.Join(source, rel))); err != nil {
			t.Errorf("expected backup of %s: %v", rel, err)
		}
	}
	for _, rel := range omit {
		if _, err := os.Lstat(backupTargetPath(target, filepath.Join(source, rel))); !os.IsNotExist(err) {
			t.Errorf("excluded file copied: %s (%v)", rel, err)
		}
	}
}

func TestBackupExcludesExplicitCoreSource(t *testing.T) {
	root := t.TempDir()
	core := filepath.Join(root, "core")
	if err := os.WriteFile(core, []byte("dump"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !backupPathExcluded(core, nil) {
		t.Fatal("explicit core file source was not excluded")
	}
}

func TestBackupExcludesExplicitGitSources(t *testing.T) {
	for _, path := range []string{"/repo/.git", "/repo/.git/objects/data", "/repo/nested/.git/config"} {
		if !backupPathExcluded(path, nil) {
			t.Errorf("Git metadata source not excluded: %s", path)
		}
	}
	for _, path := range []string{"/repo/.gitignore", "/repo/.github", "/repo/not.git/data"} {
		if backupPathExcluded(path, nil) {
			t.Errorf("nonmetadata path excluded: %s", path)
		}
	}
}

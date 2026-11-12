package domain

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"indexer/conf"
)

func TestBackupAlwaysExcludesMandatoryPaths(t *testing.T) {
	base := t.TempDir()
	source := filepath.Join(base, "source")
	target := filepath.Join(base, "target")
	keep := []string{"main.go", ".gitignore", ".github/workflows/test.yml", "nested/not.git/data", "core.go", "library/core/data", ".mozilla/firefox/other-profile/prefs.js", ".mozilla/firefox/7ar5s7y5.default-release-keep/prefs.js", ".codex/config.toml", ".codex/sessions-keep/data"}
	omit := []string{".git/config", "nested/repo/.git/objects/data", "worktree/.git", "core", "nested/core", "library/core/core", ".mozilla/firefox/7ar5s7y5.default-release/prefs.js", "home/user/.mozilla/firefox/7ar5s7y5.default-release/storage/data", ".codex/sessions/data", "home/user/.codex/sessions/nested/data"}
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
		t.Errorf("source size=%d, want %d (mandatory paths must be excluded)", estimate.SourceSize, len(keep)*4)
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

func TestBackupExcludesExplicitCodexSessionSources(t *testing.T) {
	for _, path := range []string{".codex/sessions", "/home/kyz/.codex/sessions", "/home/kyz/.codex/sessions/nested/data"} {
		if !backupPathExcluded(path, nil) {
			t.Errorf("Codex session source not excluded: %s", path)
		}
	}
	for _, path := range []string{"/home/kyz/.codex/config.toml", "/home/kyz/.codex/sessions-keep/data", "/home/kyz/not.codex/sessions/data"} {
		if backupPathExcluded(path, nil) {
			t.Errorf("unrelated path excluded: %s", path)
		}
	}
}

func TestBackupExcludesExplicitFirefoxProfileSources(t *testing.T) {
	for _, path := range []string{
		"/home/kyz/.mozilla/firefox/7ar5s7y5.default-release",
		"/home/kyz/.mozilla/firefox/7ar5s7y5.default-release/storage/data",
		".mozilla/firefox/7ar5s7y5.default-release/prefs.js",
	} {
		if !backupPathExcluded(path, nil) {
			t.Errorf("Firefox profile source not excluded: %s", path)
		}
	}
	for _, path := range []string{
		"/home/kyz/.mozilla/firefox/other-profile/prefs.js",
		"/home/kyz/.mozilla/firefox/7ar5s7y5.default-release-keep/prefs.js",
		"/home/kyz/not.mozilla/firefox/7ar5s7y5.default-release/prefs.js",
	} {
		if backupPathExcluded(path, nil) {
			t.Errorf("unrelated profile path excluded: %s", path)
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

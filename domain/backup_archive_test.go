package domain

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"indexer/conf"
)

func TestBackupArchiveManifestHasOpaqueSourceIDsAndPrivatePaths(t *testing.T) {
	root := t.TempDir()
	source := filepath.Join(root, "private-source-name")
	if err := os.MkdirAll(filepath.Join(source, "cache"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "keep.txt"), []byte("keep"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "cache", "skip.txt"), []byte("skip"), 0o600); err != nil {
		t.Fatal(err)
	}
	dom := New(conf.Config{
		BackupSources:  []string{source},
		ExcludeSources: []string{filepath.Join(source, "cache")},
	})

	manifest, err := dom.backupArchiveManifest()
	if err != nil {
		t.Fatal(err)
	}
	if len(manifest.Sources) != 1 {
		t.Fatalf("manifest source count = %d, want 1", len(manifest.Sources))
	}
	item := manifest.Sources[0]
	if item.ID == "" || strings.Contains(item.ID, source) || item.ArchivePrefix == "" || item.SourceBytes != 4 || item.Files != 1 {
		t.Fatalf("unexpected private source metadata: %#v", item)
	}
	raw, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), source) || strings.Contains(string(raw), "keep.txt") {
		t.Fatalf("manifest exposed a source path: %s", raw)
	}
}

func TestBackupArchiveManifestKeepsAvailableSourcesWhenOthersAreMissing(t *testing.T) {
	root := t.TempDir()
	available := filepath.Join(root, "available")
	if err := os.MkdirAll(available, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(available, "file.txt"), []byte("available"), 0o600); err != nil {
		t.Fatal(err)
	}
	dom := New(conf.Config{
		BackupSources: []string{filepath.Join(root, "missing"), available, available, filepath.Join(available, "file.txt")},
	})
	manifest, err := dom.backupArchiveManifest()
	if err != nil {
		t.Fatal(err)
	}
	if len(manifest.Sources) != 1 || manifest.SkippedSources != 1 {
		t.Fatalf("partial manifest = %#v, want one available and one skipped source", manifest)
	}
}

func TestStreamBackupArchiveProducesExcludedZstdTar(t *testing.T) {
	zstd, err := exec.LookPath("zstd")
	if err != nil {
		t.Skip("zstd is not installed")
	}
	root := t.TempDir()
	source := filepath.Join(root, "private-source-name")
	if err := os.MkdirAll(filepath.Join(source, "cache"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "keep.txt"), []byte("kept data"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "cache", "skip.txt"), []byte("excluded data"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("keep.txt", filepath.Join(source, "link.txt")); err != nil {
		t.Fatal(err)
	}
	dom := New(conf.Config{
		BackupSources:  []string{source},
		ExcludeSources: []string{filepath.Join(source, "cache")},
	})
	manifest, err := dom.backupArchiveManifest()
	if err != nil {
		t.Fatal(err)
	}

	var compressed bytes.Buffer
	if err := dom.streamBackupArchive(manifest.Sources[0].ID, &compressed); err != nil {
		t.Fatal(err)
	}
	command := exec.Command(zstd, "-q", "-d", "-c")
	command.Stdin = bytes.NewReader(compressed.Bytes())
	tarBytes, err := command.Output()
	if err != nil {
		t.Fatalf("decompress archive: %v", err)
	}
	reader := tar.NewReader(bytes.NewReader(tarBytes))
	entries := map[string]*tar.Header{}
	for {
		header, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		entries[header.Name] = header
	}
	rootEntry := strings.TrimLeft(filepath.ToSlash(source), "/")
	if _, ok := entries[rootEntry+"/keep.txt"]; !ok {
		t.Fatalf("archive omitted source file; entries=%v", mapKeys(entries))
	}
	if _, ok := entries[rootEntry+"/cache/skip.txt"]; ok {
		t.Fatalf("archive included excluded file; entries=%v", mapKeys(entries))
	}
	if link, ok := entries[rootEntry+"/link.txt"]; !ok || link.Typeflag != tar.TypeSymlink || link.Linkname != "keep.txt" {
		t.Fatalf("archive did not preserve source symlink: %#v", link)
	}
	for _, header := range entries {
		if strings.HasPrefix(header.Name, "/") || strings.Contains(header.Name, "../") {
			t.Fatalf("archive contains unsafe path %q", header.Name)
		}
		if header.Uid != 0 || header.Gid != 0 {
			t.Fatalf("archive preserves source ownership: uid=%d gid=%d", header.Uid, header.Gid)
		}
	}
}

func TestStreamBackupArchiveRejectsUnknownSourceID(t *testing.T) {
	dom := New(conf.Config{BackupSources: []string{t.TempDir()}})
	var output bytes.Buffer
	if err := dom.streamBackupArchive("unknown-source", &output); err == nil {
		t.Fatal("unknown source ID was accepted")
	}
	if output.Len() != 0 {
		t.Fatalf("unknown source wrote %d bytes", output.Len())
	}
}

func TestBackupHelperInstallerRestrictsSudoToActionWrapper(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "scripts", "install-backup-sudoers.sh"))
	if err != nil {
		t.Fatal(err)
	}
	script := string(raw)
	for _, want := range []string{
		`"\$1" != "backup-helper"`,
		`backup/estimate|backup/run|backup/archive-sources|backup/archive-stream)`,
		`exec "$binary_path" backup-helper "\$action" "\$payload"`,
		`printf '%s ALL=(root) NOPASSWD: %s\n' "$backup_user" "$helper_path"`,
		`--rollback ROLLBACK_ID`,
		`cp -a "$path_value" "$backup_dir/$name"`,
		`restore_one wrapper "$helper_path"`,
	} {
		if !strings.Contains(script, want) {
			t.Errorf("installer is missing restricted helper form %q", want)
		}
	}
	if strings.Contains(script, `"$backup_user" "$binary_path" >`) {
		t.Fatal("sudoers grants direct access to the root helper binary")
	}
	validation := strings.Index(script, `visudo -cf "$stage_sudoers"`)
	applyStart := strings.Index(script, `apply_started=1`)
	binaryInstall := strings.Index(script, `mv -f "$stage_binary" "$binary_path"`)
	wrapperInstall := strings.Index(script, `mv -f "$stage_wrapper" "$helper_path"`)
	sudoersInstall := strings.Index(script, `mv -f "$stage_sudoers" "$sudoers_path"`)
	if validation < 0 || applyStart < 0 || binaryInstall < applyStart || wrapperInstall < binaryInstall || sudoersInstall < wrapperInstall {
		t.Fatal("installer must validate and stage all paths, then publish in order with rollback available")
	}
}

func mapKeys(values map[string]*tar.Header) []string {
	keys := make([]string, 0, len(values))
	for key := range values {
		keys = append(keys, key)
	}
	return keys
}

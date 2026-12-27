package presentation

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"indexer/conf"
	"indexer/domain"
)

func TestBackupArchiveRoutesRequireActualLoopbackPeer(t *testing.T) {
	root := t.TempDir()
	source := filepath.Join(root, "private-source")
	if err := os.MkdirAll(source, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "file.txt"), []byte("data"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("INDEXER_BACKUP_HELPER_CHILD", "1")
	server := httptest.NewServer((&WebServer{Domain: domain.New(conf.Config{BackupSources: []string{source}})}).Handler())
	defer server.Close()
	request, err := http.NewRequest(http.MethodGet, server.URL+"/api/internal/backup/archive/not-an-id", nil)
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("X-Real-IP", "192.0.2.1")
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusBadRequest {
		t.Fatalf("forwarded header changed loopback check: status=%d, want %d", response.StatusCode, http.StatusBadRequest)
	}
}

func TestBackupArchiveSourceRouteReturnsOnlyLocalManifestMetadata(t *testing.T) {
	root := t.TempDir()
	source := filepath.Join(root, "private-source")
	if err := os.MkdirAll(source, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "file.txt"), []byte("archive data"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("INDEXER_BACKUP_HELPER_CHILD", "1")
	server := httptest.NewServer((&WebServer{Domain: domain.New(conf.Config{BackupSources: []string{source}})}).Handler())
	defer server.Close()
	response, err := http.Get(server.URL + "/api/internal/backup/archive/sources")
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	var manifest domain.BackupArchiveManifest
	if err := json.NewDecoder(response.Body).Decode(&manifest); err != nil {
		t.Fatal(err)
	}
	if response.StatusCode != http.StatusOK || len(manifest.Sources) != 1 || manifest.Sources[0].SourceBytes != int64(len("archive data")) {
		t.Fatalf("status=%d manifest=%#v", response.StatusCode, manifest)
	}
	encoded, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), source) || strings.Contains(string(encoded), "file.txt") {
		t.Fatalf("source route exposed a path: %s", encoded)
	}
}

func TestBackupArchiveStreamRouteServesZstdBytesToLoopback(t *testing.T) {
	zstd, err := exec.LookPath("zstd")
	if err != nil {
		t.Skip("zstd is not installed")
	}
	root := t.TempDir()
	source := filepath.Join(root, "source")
	if err := os.MkdirAll(source, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "file.txt"), []byte("stream fixture"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("INDEXER_BACKUP_HELPER_CHILD", "1")
	server := httptest.NewServer((&WebServer{Domain: domain.New(conf.Config{BackupSources: []string{source}})}).Handler())
	defer server.Close()
	response, err := http.Get(server.URL + "/api/internal/backup/archive/sources")
	if err != nil {
		t.Fatal(err)
	}
	var manifest domain.BackupArchiveManifest
	if err := json.NewDecoder(response.Body).Decode(&manifest); err != nil {
		_ = response.Body.Close()
		t.Fatal(err)
	}
	_ = response.Body.Close()
	if response.StatusCode != http.StatusOK || len(manifest.Sources) != 1 {
		t.Fatalf("source manifest status=%d sources=%d", response.StatusCode, len(manifest.Sources))
	}
	stream, err := http.Get(server.URL + "/api/internal/backup/archive/" + manifest.Sources[0].ID)
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Body.Close()
	if stream.StatusCode != http.StatusOK || stream.Header.Get("Content-Type") != "application/zstd" {
		t.Fatalf("stream status=%d content-type=%q", stream.StatusCode, stream.Header.Get("Content-Type"))
	}
	compressed, err := io.ReadAll(stream.Body)
	if err != nil {
		t.Fatal(err)
	}
	command := exec.Command(zstd, "-q", "-t", "-")
	command.Stdin = bytes.NewReader(compressed)
	if err := command.Run(); err != nil {
		t.Fatalf("loopback response is not a valid zstd stream: %v", err)
	}
}

func TestBackupArchiveRouteRejectsMalformedSourceID(t *testing.T) {
	t.Setenv("INDEXER_BACKUP_HELPER_CHILD", "1")
	server := httptest.NewServer((&WebServer{Domain: domain.New(conf.Config{})}).Handler())
	defer server.Close()
	response, err := http.Get(server.URL + "/api/internal/backup/archive/not-an-id")
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusBadRequest {
		t.Fatalf("malformed source ID status=%d, want %d", response.StatusCode, http.StatusBadRequest)
	}
}

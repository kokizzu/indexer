package mediaarchive

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

type fakeClickHouse struct {
	rows     map[string]artifact
	skipPath string
}

func TestMigrationExplicitlyCompressesArtifactContent(t *testing.T) {
	_, file, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("could not locate package test file")
	}
	migration, err := os.ReadFile(filepath.Join(filepath.Dir(file), "..", "migrations", "006_media_text_artifacts.sql"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(migration), "content String CODEC(ZSTD(3))") {
		t.Fatal("ClickHouse artifact content must use explicit ZSTD(3) compression")
	}
}

func (f *fakeClickHouse) Insert(_ string, body string) error {
	if f.rows == nil {
		f.rows = make(map[string]artifact)
	}
	for _, line := range strings.Split(strings.TrimSpace(body), "\n") {
		if line == "" {
			continue
		}
		var item artifact
		if err := json.Unmarshal([]byte(line), &item); err != nil {
			return err
		}
		if item.Path == f.skipPath {
			continue
		}
		f.rows[item.Path] = item
	}
	return nil
}

func (f *fakeClickHouse) Query(query string) ([]map[string]any, error) {
	switch {
	case strings.Contains(query, "FROM system.columns"):
		return []map[string]any{{"compression_codec": "CODEC(ZSTD(3))"}}, nil
	case strings.Contains(query, "FROM system.parts_columns"):
		var size int64
		for _, item := range f.rows {
			size += item.ContentSize
		}
		return []map[string]any{{"compressed": size / 2, "uncompressed": size}}, nil
	case strings.Contains(query, "FROM media_text_artifacts FINAL"):
		var out []map[string]any
		stringFields := strings.Contains(query, "toString(source_mtime_ns)")
		for path, item := range f.rows {
			if !strings.Contains(query, quoteClickHouse(path)) {
				continue
			}
			h := sha256.Sum256([]byte(item.Content))
			actualHash := hex.EncodeToString(h[:])
			row := map[string]any{
				"path": path, "source_sha256": item.SourceSHA256,
				"content_sha256": item.ContentSHA256, "actual_content_sha256": strings.ToUpper(actualHash),
				"encoding": item.Encoding,
			}
			if stringFields {
				row["source_size"] = fmt.Sprint(item.SourceSize)
				row["source_mtime_ns"] = fmt.Sprint(item.SourceMTimeNS)
				row["content_size"] = fmt.Sprint(item.ContentSize)
				row["redacted"] = fmt.Sprint(int64(item.Redacted))
				row["redactions"] = fmt.Sprint(item.Redactions)
				row["archive_version"] = fmt.Sprint(item.ArchiveVer)
				row["actual_content_sha256"] = actualHash
			} else {
				row["source_size"] = float64(item.SourceSize)
				row["source_mtime_ns"] = float64(item.SourceMTimeNS)
				row["content_size"] = float64(item.ContentSize)
				row["redacted"] = float64(item.Redacted)
				row["redactions"] = float64(item.Redactions)
				row["archive_version"] = float64(item.ArchiveVer)
			}
			out = append(out, row)
		}
		return out, nil
	default:
		return nil, fmt.Errorf("unexpected query: %s", query)
	}
}

func TestArchiveVerifiesCompressionAndRetiresExactFrozenSelection(t *testing.T) {
	root := t.TempDir()
	textPath := filepath.Join(root, "aliases.tsv")
	logPath := filepath.Join(root, "diagnostic.log")
	hiddenPath := filepath.Join(root, ".recovery", "previous.log")
	if err := os.WriteFile(textPath, []byte("alias\tapi_key\nfilm\tprivate-key\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(logPath, []byte("worker done\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(hiddenPath), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(hiddenPath, []byte("recovery record\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	ch := &fakeClickHouse{}
	manager, err := Open(filepath.Join(t.TempDir(), "archive.sqlite"), ch)
	if err != nil {
		t.Fatal(err)
	}
	defer manager.Close()

	planned, err := manager.Plan([]string{root})
	if err != nil || planned.Planned != 3 {
		t.Fatalf("plan summary=%+v err=%v", planned, err)
	}
	archived, err := manager.Archive()
	if err != nil || archived.Archived != 3 || archived.Failed != 0 {
		t.Fatalf("archive summary=%+v err=%v", archived, err)
	}
	codecSummary, codec, compressed, uncompressed, err := manager.Verify()
	if err != nil || codec != "CODEC(ZSTD(3))" || codecSummary.Archived != 3 || compressed >= uncompressed {
		t.Fatalf("verify summary=%+v codec=%q compressed=%d uncompressed=%d err=%v", codecSummary, codec, compressed, uncompressed, err)
	}
	if strings.Contains(ch.rows[textPath].Content, "private-key") || ch.rows[textPath].Redactions != 1 {
		t.Fatalf("credential-shaped value was not safely redacted: %+v", ch.rows[textPath])
	}

	batchID, preview, err := manager.PrepareRetire()
	if err != nil || batchID == "" || preview.RetireReady != 2 {
		t.Fatalf("retirement preview=%+v id=%q err=%v", preview, batchID, err)
	}
	items, err := manager.RetirementPreview(batchID)
	if err != nil || len(items) != 2 || items[0].Path != textPath || items[1].Path != logPath {
		t.Fatalf("exact retirement files=%+v err=%v", items, err)
	}
	retired, err := manager.Retire(batchID)
	if err != nil || retired.Retired != 2 || retired.Archived != 1 {
		t.Fatalf("retirement summary=%+v err=%v", retired, err)
	}
	for _, path := range []string{textPath, logPath} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatalf("verified source still exists: %s (err=%v)", path, err)
		}
	}
	if _, err := os.Stat(hiddenPath); err != nil {
		t.Fatalf("hidden recovery source must not be retired: %s (err=%v)", hiddenPath, err)
	}
}

func TestArchiveRefusesSourceChangedAfterPlan(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "pending.tsv")
	if err := os.WriteFile(path, []byte("original\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	ch := &fakeClickHouse{}
	manager, err := Open(filepath.Join(t.TempDir(), "archive.sqlite"), ch)
	if err != nil {
		t.Fatal(err)
	}
	defer manager.Close()
	if _, err := manager.Plan([]string{root}); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("changed\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := manager.Archive(); err == nil {
		t.Fatal("expected changed source to be refused")
	}
	if len(ch.rows) != 0 {
		t.Fatalf("changed source was inserted into ClickHouse: %d rows", len(ch.rows))
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("changed source was deleted: %v", err)
	}
}

func TestCancelRetirementPreviewClearsOnlyExactSelection(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "pending.tsv")
	if err := os.WriteFile(path, []byte("alias\tvalue\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	manager, err := Open(filepath.Join(t.TempDir(), "archive.sqlite"), &fakeClickHouse{})
	if err != nil {
		t.Fatal(err)
	}
	defer manager.Close()
	if _, err := manager.Plan([]string{root}); err != nil {
		t.Fatal(err)
	}
	if _, err := manager.Archive(); err != nil {
		t.Fatal(err)
	}
	batchID, preview, err := manager.PrepareRetire()
	if err != nil || preview.RetireReady != 1 {
		t.Fatalf("retirement preview=%+v id=%q err=%v", preview, batchID, err)
	}
	status, err := manager.CancelRetirementPreview(batchID)
	if err != nil || status.RetireReady != 0 || status.Archived != 1 {
		t.Fatalf("cancel summary=%+v err=%v", status, err)
	}
	if _, err := manager.RetirementPreview(batchID); err == nil {
		t.Fatal("canceled retirement preview unexpectedly remains valid")
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("canceling preview changed source file: %v", err)
	}
}

func TestOneUnverifiedArtifactDoesNotBlockVerifiedRetirement(t *testing.T) {
	root := t.TempDir()
	goodPath := filepath.Join(root, "good.tsv")
	badPath := filepath.Join(root, "bad.log")
	for path, content := range map[string]string{goodPath: "good\n", badPath: "bad\n"} {
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	ch := &fakeClickHouse{skipPath: badPath}
	manager, err := Open(filepath.Join(t.TempDir(), "archive.sqlite"), ch)
	if err != nil {
		t.Fatal(err)
	}
	defer manager.Close()
	if _, err := manager.Plan([]string{root}); err != nil {
		t.Fatal(err)
	}
	archived, err := manager.Archive()
	if err == nil || archived.Archived != 1 || archived.Failed != 1 {
		t.Fatalf("archive summary=%+v err=%v; want one verified and one failed", archived, err)
	}
	batchID, preview, err := manager.PrepareRetire()
	if err != nil || batchID == "" || preview.RetireReady != 1 {
		t.Fatalf("retirement preview=%+v id=%q err=%v; failed file must not block the good one", preview, batchID, err)
	}
	retired, err := manager.Retire(batchID)
	if err != nil || retired.Retired != 1 || retired.Failed != 1 {
		t.Fatalf("retirement summary=%+v err=%v", retired, err)
	}
	if _, err := os.Stat(goodPath); !os.IsNotExist(err) {
		t.Fatalf("verified source was not retired: %s (err=%v)", goodPath, err)
	}
	if _, err := os.Stat(badPath); err != nil {
		t.Fatalf("unverified source was deleted: %s (err=%v)", badPath, err)
	}
}

package mediaops

import (
	"bytes"
	"compress/zlib"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestReadPlanPrefersCompressedSQLiteStateOverStaleTSV(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "sort_finished_qbt_current_plan.tsv")
	stale := "action\tstatus\thash\tqbt_name\tsource\tdestination_dir\tdestination\treason\n" +
		"move\tapply\told-hash\tStale plan\t/incoming/old.mkv\t/media/_as/Old\t/media/_as/Old/old.mkv\told\n"
	if err := os.WriteFile(path, []byte(stale), 0o600); err != nil {
		t.Fatal(err)
	}
	current := []map[string]string{{
		"action": "move", "status": "apply", "hash": "current-hash", "qbt_name": "Current plan",
		"source": "/incoming/current.mkv", "destination_dir": "/media/_as/Current",
		"destination": "/media/_as/Current/current.mkv", "reason": "fresh SQLite row",
	}}
	payload, err := json.Marshal(current)
	if err != nil {
		t.Fatal(err)
	}
	var compressed bytes.Buffer
	writer := zlib.NewWriter(&compressed)
	if _, err := writer.Write(payload); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	database, err := sql.Open("sqlite", filepath.Join(dir, "sorter-state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	if _, err := database.Exec(`CREATE TABLE sorter_state (
		name TEXT PRIMARY KEY, codec TEXT NOT NULL, payload BLOB NOT NULL,
		uncompressed_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, updated_at INTEGER NOT NULL
	)`); err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(payload)
	if _, err := database.Exec(`INSERT INTO sorter_state VALUES(?,?,?,?,?,?)`, filepath.Base(path), "zlib",
		compressed.Bytes(), len(payload), hex.EncodeToString(digest[:]), int64(123)); err != nil {
		t.Fatal(err)
	}

	items, err := ReadPlan(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(items) != 1 || items[0].ID != "current-hash" || items[0].Title != "Current plan" {
		t.Fatalf("ReadPlan returned stale TSV instead of SQLite row: %+v", items)
	}
	stamp, err := sorterStateStamp(path)
	if err != nil || stamp != "sqlite:123" {
		t.Fatalf("SQLite state stamp=%q err=%v", stamp, err)
	}
	if _, err := database.Exec(`UPDATE sorter_state SET updated_at=? WHERE name=?`, int64(124), filepath.Base(path)); err != nil {
		t.Fatal(err)
	}
	updatedStamp, err := sorterStateStamp(path)
	if err != nil || updatedStamp != "sqlite:124" || updatedStamp == stamp {
		t.Fatalf("updated SQLite state stamp=%q previous=%q err=%v", updatedStamp, stamp, err)
	}
}

func TestReadPlanPreservesOnlyApplyRowsAsPending(t *testing.T) {
	path := filepath.Join(t.TempDir(), "plan.tsv")
	data := "action\tstatus\thash\tqbt_name\tsource\tsource_size\tdestination_dir\tdestination\treason\n" +
		"move\tapply\thash-1\tExample S01E01\t/incoming/e01.mkv\t123\t/media/_as-new/Example\t/media/_as-new/Example/e01.mkv\tverified route\n" +
		"hold\treview\thash-2\tUnmapped item\t/incoming/other.mkv\t456\t\t\tambiguous title\n"
	if err := os.WriteFile(path, []byte(data), 0o600); err != nil {
		t.Fatal(err)
	}
	items, err := ReadPlan(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(items) != 2 || items[0].State != "pending" || items[0].Category != "_as-new" || items[0].SizeBytes != 123 || items[0].DestinationScope != "/media/_as-new/Example" {
		t.Fatalf("unexpected apply row: %+v", items)
	}
	if items[1].State != "held" || items[1].Reason != "hold: ambiguous title" {
		t.Fatalf("unexpected review row: %+v", items[1])
	}
}

func TestReadPlanCapturesSuccessfulSeasonMergeIndexChanges(t *testing.T) {
	path := filepath.Join(t.TempDir(), "plan.tsv")
	data := "action\tstatus\thash\tqbt_name\tsource\tdestination_dir\tdestination\tmerge_plan\tmerge_sources\treason\n" +
		"delete_qbt_duplicate\tapply\thash-1\tExample S01E12\t/incoming/duplicate.mkv\t/library/Example S01\t/library/Example S01/E12.mkv\tmove=>/library/Old/E01.mkv=>/library/Example S01/E01.mkv|delete=>/library/Old/E02.mkv=>/library/Example S01/E02.mkv\t/library/Old\tmerge aliases\n"
	if err := os.WriteFile(path, []byte(data), 0o600); err != nil {
		t.Fatal(err)
	}
	items, err := ReadPlan(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(items) != 1 || len(items[0].PathChanges) != 3 {
		t.Fatalf("plan merge changes = %+v, want two file changes and one removed alias root", items)
	}
	want := []PathChange{
		{SourcePath: "/library/Old/E01.mkv", DestinationPath: "/library/Example S01/E01.mkv", DestinationScope: "/library/Example S01"},
		{SourcePath: "/library/Old/E02.mkv", DestinationPath: "", DestinationScope: "/library/Example S01"},
		{SourcePath: "/library/Old", DestinationPath: "/library/Example S01", DestinationScope: "/library/Example S01"},
	}
	for i := range want {
		if items[0].PathChanges[i] != want[i] {
			t.Fatalf("merge change %d = %+v, want %+v", i, items[0].PathChanges[i], want[i])
		}
	}
}

func TestWorkflowStreamsActualMakeTargetOutput(t *testing.T) {
	dir := t.TempDir()
	sorterDir := filepath.Join(dir, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	makefile := "plan-sort-finished-qbt-current:\n\t@printf 'planning started\\n'\n"
	if err := os.WriteFile(filepath.Join(dir, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}
	var output []string
	workflow := Workflow{Dir: dir}
	if err := workflow.runTarget(t.Context(), "plan-sort-finished-qbt-current", func(line string) { output = append(output, line) }); err != nil {
		t.Fatal(err)
	}
	if len(output) != 1 || !strings.Contains(output[0], "planning started") {
		t.Fatalf("unexpected streamed output: %#v", output)
	}
}

func TestReadApplyResultsMapsHashToOutcome(t *testing.T) {
	path := filepath.Join(t.TempDir(), "results.tsv")
	data := "hash\tresult\tdetail\n" + "hash-1\tmoved_and_qbt_removed\tverified qB move\n"
	if err := os.WriteFile(path, []byte(data), 0o600); err != nil {
		t.Fatal(err)
	}
	results, err := ReadApplyResults(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(results) != 1 || results[0].ID != "hash-1" || results[0].Result != "moved_and_qbt_removed" {
		t.Fatalf("unexpected apply results: %+v", results)
	}
}

package mediaops

import (
	"bytes"
	"compress/zlib"
	"crypto/sha256"
	"database/sql"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestSorterMergeOnlyAcceptsProvenSiblingMove(t *testing.T) {
	plan := map[string]string{
		"action": "move_remove_qbt", "status": "apply", "delete_files": "false",
		"merge_sources": "/stage/old", "merge_count": "1", "destination_dir": "/stage/new",
		"merge_plan": "move=>/stage/old/E05.mkv=>/stage/new/E05.mkv",
	}
	result := map[string]string{"result": "moved_and_qbt_removed"}
	for k, v := range plan {
		result[k] = v
	}
	if err := validateSorterMerge("/stage/old", plan, result); err != nil {
		t.Fatal(err)
	}
	for key, value := range map[string]string{
		"merge_sources": "/other", "merge_count": "2", "destination_dir": "/other/new",
		"merge_plan": "move=>/stage/old/E05.mkv=>/stage/new/E02.mkv", "delete_files": "true",
	} {
		old := plan[key]
		plan[key] = value
		if validateSorterMerge("/stage/old", plan, result) == nil {
			t.Fatal("accepted different result", key)
		}
		result[key] = value
		if validateSorterMerge("/stage/old", plan, result) == nil {
			t.Fatal("accepted unsafe operation", key)
		}
		plan[key], result[key] = old, old
	}
	result["result"] = "failed"
	if validateSorterMerge("/stage/old", plan, result) == nil {
		t.Fatal("accepted failed result")
	}
}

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

func TestReadPlanPreservesActionForRunnerGuards(t *testing.T) {
	path := filepath.Join(t.TempDir(), "plan.tsv")
	data := "action\tstatus\thash\tqbt_name\tsource\tdestination_dir\tdestination\treason\n" +
		"merge_qbt_batch\tapply\thash-1\tExample S01\t/incoming/Example S01E01.mkv\t/library/Example S01\t/library/Example S01\tvalidated batch\n"
	if err := os.WriteFile(path, []byte(data), 0o600); err != nil {
		t.Fatal(err)
	}
	items, err := ReadPlan(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(items) != 1 || items[0].Action != "merge_qbt_batch" {
		t.Fatalf("plan action not preserved for runner guard: %+v", items)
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

func TestWorkflowPlanHnimeLoadsDurableQueueEnvelope(t *testing.T) {
	itemID := "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
	payload := `{"qbt_hash":"0123456789abcdef0123456789abcdef01234567","canonical_root":"/media/kyz/sshflashtor/_hnime"}`
	item := map[string]any{
		"id": itemID, "title": "Example [2Ew0]",
		"state": "pending", "reason": "verified completed manifest", "sourcePath": "/media/kyz/sshhlashtor/_hnime/Example",
		"destinationPath":  "/media/kyz/sshflashtor/_hnime/Example [2Ew0]",
		"destinationScope": "/media/kyz/sshflashtor/_hnime", "category": "Hnime", "sizeBytes": 123,
		"payload": json.RawMessage(payload),
	}
	envelope, err := json.Marshal(map[string]any{"items": []any{item}})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "media-sort-hnime-plan:\n\t@printf '%s\\n' " + testShellQuote(string(envelope)) + "\n"
	workflow := testWorkflow(t, makefile)
	items, err := workflow.PlanHnime(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(items) != 1 || items[0].ID != itemID || items[0].State != "pending" || items[0].SizeBytes != 123 {
		t.Fatalf("unexpected Hnime items: %+v", items)
	}
	if string(items[0].Payload) != payload || items[0].DestinationScope != "/media/kyz/sshflashtor/_hnime" {
		t.Fatalf("Hnime payload/scope not preserved: payload=%s item=%+v", items[0].Payload, items[0])
	}
}

func TestWorkflowApplyHnimeItemPassesPayloadAndStreamsReceipt(t *testing.T) {
	hash := "0123456789abcdef0123456789abcdef01234567"
	payload := `{"qbt_hash":"0123456789abcdef0123456789abcdef01234567"}`
	receipt, err := json.Marshal(HnimeApplyResult{
		Hash: hash, SourcePath: "/media/kyz/sshhlashtor/_hnime/Example",
		DestinationScope: "/media/kyz/sshflashtor/_hnime", Changed: true,
		QBTRemoved: true, Detail: "manifest verified; files retained",
	})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "media-sort-hnime-apply-item:\n" +
		"\t@IFS= read -r payload; test \"$$payload\" = " + testShellQuote(payload) + " || exit 8; printf '%s\\n' 'verified move' >&2; printf '%s\\n' " + testShellQuote(string(receipt)) + "\n"
	workflow := testWorkflow(t, makefile)
	var lines []string
	got, err := workflow.ApplyHnimeItem(t.Context(), []byte(payload), func(line string) { lines = append(lines, line) })
	if err != nil {
		t.Fatal(err)
	}
	if got.Hash != hash || !got.Changed || !got.QBTRemoved || got.DestinationScope != "/media/kyz/sshflashtor/_hnime" {
		t.Fatalf("unexpected Hnime apply receipt: %+v", got)
	}
	if !reflect.DeepEqual(lines, []string{"verified move"}) {
		t.Fatalf("streamed apply activity = %#v", lines)
	}
}

func TestWorkflowApplyHnimeItemPreservesWorkerError(t *testing.T) {
	workerError := "destination is occupied: /media/kyz/sshflashtor/_hnime/Example [2Ew0]"
	workerJSON, err := json.Marshal(map[string]any{"ok": false, "error": workerError})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "media-sort-hnime-apply-item:\n" +
		"\t@printf '%s\\n' " + testShellQuote(string(workerJSON)) + "; exit 1\n"
	workflow := testWorkflow(t, makefile)
	_, err = workflow.ApplyHnimeItem(t.Context(), []byte(`{"qbt_hash":"0123456789abcdef0123456789abcdef01234567"}`), nil)
	if err == nil || !strings.Contains(err.Error(), workerError) {
		t.Fatalf("ApplyHnimeItem error = %v, want worker detail %q", err, workerError)
	}
}

func TestWorkflowPlanGroupsMatchesReadPlanConversion(t *testing.T) {
	rows := []map[string]string{
		{
			"action": "delete_qbt_duplicate", "status": "apply", "hash": "hash-1", "qbt_name": "Example S01E12",
			"source": "/incoming/e12.mkv", "source_size": "123", "destination_dir": "/library/Example S01",
			"destination": "/library/Example S01/e12.mkv", "reason": "alias merge", "merge_count": "2",
			"merge_plan":    "move=>/library/Old/E01.mkv=>/library/Example S01/E01.mkv|delete=>/library/Old/E02.mkv=>/library/Example S01/E02.mkv",
			"merge_sources": "/library/Old", "cleanup_extras": `[{"path":"/library/Example S01/sample.txt"}]`,
		},
		{
			"action": "hold", "status": "review", "hash": "hash-2", "qbt_name": "Unmapped item",
			"source": "/incoming/other.mkv", "source_size": "456", "reason": "ambiguous title",
		},
	}
	planPath := filepath.Join(t.TempDir(), "plan.tsv")
	writePlanTSVRows(t, planPath, rows)
	want, err := ReadPlan(planPath)
	if err != nil {
		t.Fatal(err)
	}

	firstGroup, err := json.Marshal(rows[:1])
	if err != nil {
		t.Fatal(err)
	}
	secondGroup, err := json.Marshal(rows[1:])
	if err != nil {
		t.Fatal(err)
	}
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@printf '%s\\n' 'planning started'\n" +
		"\t@printf '%s\\n' " + testShellQuote(planGroupPrefix+string(firstGroup)) + "\n" +
		"\t@printf '%s\\n' " + testShellQuote(planGroupPrefix+string(secondGroup)) + "\n" +
		"\t@printf '%s\\n' 'planner diagnostic' >&2\n"
	workflow := testWorkflow(t, makefile)
	var lines []string
	var streamed []PlanItem
	groupCount := 0
	if err := workflow.PlanGroups(t.Context(), func(line string) { lines = append(lines, line) }, func(items []PlanItem) error {
		groupCount++
		streamed = append(streamed, items...)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if groupCount != 2 {
		t.Fatalf("processed %d title groups, want 2", groupCount)
	}
	if !reflect.DeepEqual(streamed, want) {
		t.Fatalf("stream conversion differs from ReadPlan:\nstream: %+v\nfile:   %+v", streamed, want)
	}
	if !reflect.DeepEqual(lines, []string{"planning started", "planner diagnostic"}) {
		t.Fatalf("forwarded lines = %#v", lines)
	}
}

func TestWorkflowPlanGroupsDrainsAndForwardsAfterMalformedEvent(t *testing.T) {
	malformed := planGroupPrefix + `{not-json}`
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@printf '%s\\n' 'before event'\n" +
		"\t@printf '%s\\n' " + testShellQuote(malformed) + "\n" +
		"\t@printf '%s\\n' 'after event'\n" +
		"\t@printf '%s\\n' 'stderr drained' >&2\n"
	workflow := testWorkflow(t, makefile)
	var lines []string
	groupCalled := false
	err := workflow.PlanGroups(t.Context(), func(line string) { lines = append(lines, line) }, func([]PlanItem) error {
		groupCalled = true
		return nil
	})
	if err == nil || !strings.Contains(err.Error(), "decode plan group 1") {
		t.Fatalf("PlanGroups error = %v, want malformed group error", err)
	}
	if groupCalled {
		t.Fatal("onGroup was called for malformed JSON")
	}
	for _, want := range []string{"before event", "after event", "stderr drained"} {
		if !slicesContains(lines, want) {
			t.Errorf("forwarded output %#v is missing %q", lines, want)
		}
	}
}

func TestWorkflowPlanGroupsDrainsAfterCallbackError(t *testing.T) {
	group, err := json.Marshal([]map[string]string{{"hash": "hash-1", "status": "apply"}})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@printf '%s\\n' " + testShellQuote(planGroupPrefix+string(group)) + "\n" +
		"\t@printf '%s\\n' 'after callback error'\n"
	workflow := testWorkflow(t, makefile)
	wantErr := errors.New("durable queue unavailable")
	var lines []string
	err = workflow.PlanGroups(t.Context(), func(line string) { lines = append(lines, line) }, func(items []PlanItem) error {
		if len(items) != 1 || items[0].ID != "hash-1" {
			t.Fatalf("unexpected streamed items: %+v", items)
		}
		return wantErr
	})
	if !errors.Is(err, wantErr) {
		t.Fatalf("PlanGroups error = %v, want wrapped callback error", err)
	}
	if !slicesContains(lines, "after callback error") {
		t.Fatalf("output was not drained after callback error: %#v", lines)
	}
}

func TestWorkflowPlanGroupsBufferedLetsPlannerRunAheadOneTitle(t *testing.T) {
	first, err := json.Marshal([]map[string]string{{"hash": "small-title", "status": "apply"}})
	if err != nil {
		t.Fatal(err)
	}
	second, err := json.Marshal([]map[string]string{{"hash": "next-title", "status": "apply"}})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@printf '%s\\n' " + testShellQuote(planGroupPrefix+string(first)) + "\n" +
		"\t@printf '%s\\n' 'next-title-started'\n" +
		"\t@printf '%s\\n' " + testShellQuote(planGroupPrefix+string(second)) + "\n"
	workflow := testWorkflow(t, makefile)
	nextTitle := make(chan struct{}, 1)
	var processed []string
	err = workflow.PlanGroupsBuffered(t.Context(), func(line string) {
		if line == "next-title-started" {
			nextTitle <- struct{}{}
		}
	}, func(items []PlanItem) error {
		if len(items) != 1 {
			return errors.New("unexpected plan group size")
		}
		if items[0].ID == "small-title" {
			select {
			case <-nextTitle:
			case <-time.After(2 * time.Second):
				return errors.New("planner did not start the next title while the current title was being processed")
			}
		}
		processed = append(processed, items[0].ID)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(processed, []string{"small-title", "next-title"}) {
		t.Fatalf("processed groups = %#v", processed)
	}
}

func testWorkflow(t *testing.T, makefile string) Workflow {
	t.Helper()
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "scripts", "media-sort"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "scripts", "media-sort", "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}
	return Workflow{Dir: dir}
}

func writePlanTSVRows(t *testing.T, path string, rows []map[string]string) {
	t.Helper()
	headers := []string{"action", "status", "hash", "qbt_name", "source", "source_size", "destination_dir", "destination", "reason", "merge_count", "merge_plan", "merge_sources", "cleanup_extras"}
	file, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	writer := csv.NewWriter(file)
	writer.Comma = '\t'
	if err := writer.Write(headers); err != nil {
		file.Close()
		t.Fatal(err)
	}
	for _, row := range rows {
		record := make([]string, len(headers))
		for index, header := range headers {
			record[index] = row[header]
		}
		if err := writer.Write(record); err != nil {
			file.Close()
			t.Fatal(err)
		}
	}
	writer.Flush()
	if err := writer.Error(); err != nil {
		file.Close()
		t.Fatal(err)
	}
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
}

func testShellQuote(value string) string {
	return "'" + strings.ReplaceAll(value, "'", "'\\''") + "'"
}

func slicesContains(values []string, target string) bool {
	for _, value := range values {
		if value == target {
			return true
		}
	}
	return false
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

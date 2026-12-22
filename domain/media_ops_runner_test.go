package domain

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"indexer/conf"
	"indexer/mediaops"
)

func TestNextMediaOpsBatchAppliesOneItemThenReplans(t *testing.T) {
	items := []mediaops.PlanItem{
		{ID: "held", State: "held"},
		{ID: "first", State: "pending"},
		{ID: "same-season-second", State: "pending"},
		{ID: "independent", State: "pending"},
	}
	got := nextPendingMediaOpsBatch(items)
	if len(got) != 1 || got[0].ID != "first" {
		t.Fatalf("next batch = %+v, want only first pending item", got)
	}
}

func TestApplyResultStateRecognizesBatchDuplicateDeletion(t *testing.T) {
	got := applyResultState(mediaops.ApplyResult{Result: "deleted_qbt_batch_duplicate"})
	if got != "deleted" {
		t.Fatalf("batch duplicate result state = %q, want deleted", got)
	}
}

func TestApplyResultStateRecognizesMergedDuplicateDeletion(t *testing.T) {
	got := applyResultState(mediaops.ApplyResult{Result: "deleted_qbt_duplicate_and_merged"})
	if got != "deleted" {
		t.Fatalf("merged duplicate result state = %q, want deleted", got)
	}
}

func TestApplyResultStateRecognizesMergedQBBatch(t *testing.T) {
	got := applyResultState(mediaops.ApplyResult{Result: "merged_qbt_batch_and_qbt_removed"})
	if got != "moved" {
		t.Fatalf("merged qB batch result state = %q, want moved", got)
	}
}

func TestStartMediaOpsSortRunsWorkflowAndPersistsReceipts(t *testing.T) {
	root := t.TempDir()
	planDir := filepath.Join(root, "state", "media-sort", "sorter")
	if err := os.MkdirAll(planDir, 0o700); err != nil {
		t.Fatal(err)
	}
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	hash := "0123456789abcdef0123456789abcdef01234567"
	plan := "action\tstatus\thash\tqbt_name\tsource\tsource_size\tdestination_dir\tdestination\treason\tcleanup_extras\n" +
		"move\tapply\t" + hash + "\tExample S01E01\t/incoming/e01.mkv\t123\t/media/_as/Example S01\t/media/_as/Example S01/e01.mkv\tverified\t[]\n"
	if err := os.WriteFile(filepath.Join(planDir, "sort_finished_qbt_current_plan.tsv"), []byte(plan), 0o600); err != nil {
		t.Fatal(err)
	}
	resultsPath := filepath.Join(planDir, "sort_finished_qbt_current_results.tsv")
	makefile := "plan-sort-finished-qbt-current:\n\t@printf 'plan ready\\n'\n" +
		"apply-sort-finished-qbt-current:\n\t@false\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@printf 'FULL DECODE PROGRESS 50%% time=5s speed=2.0x /incoming/e01.mkv\\n'\n" +
		"\t@sleep 0.2\n" +
		"\t@printf 'hash\\tresult\\tdetail\\n%s\\tmoved_and_qbt_removed\\tqB move verified\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'\n" +
		"\t@printf '[1/1] qB move /incoming/e01.mkv -> /media/_as/Example S01\\n'\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS Example S01E01\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	d.Store = nil
	first, err := d.StartMediaOpsSort()
	if err != nil {
		t.Fatal(err)
	}
	second, err := d.StartMediaOpsSort()
	if err != nil || second.Run.ID != first.Run.ID {
		t.Fatalf("duplicate start = %+v, first = %+v, err = %v", second.Run, first.Run, err)
	}
	seenProgress := false
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		snapshot, err := d.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(snapshot.Run.Activity, "FULL DECODE PROGRESS 50%") && snapshot.Run.CurrentItem == "Example S01E01" {
			seenProgress = true
		}
		if snapshot.Run.Status != "running" {
			if snapshot.Run.Status != "completed" || snapshot.Run.Moved != 1 || snapshot.Run.Failed != 0 || snapshot.PendingSync != 1 || !seenProgress {
				t.Fatalf("unexpected completed snapshot: %+v", snapshot)
			}
			if snapshot.Items[0].State != "moved" {
				t.Fatalf("unexpected item state: %+v", snapshot.Items[0])
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("sort worker did not finish within the test deadline")
}

func TestStartMediaOpsSortPersistsMergedDuplicateAndAllIndexChanges(t *testing.T) {
	root := t.TempDir()
	planDir := filepath.Join(root, "state", "media-sort", "sorter")
	if err := os.MkdirAll(planDir, 0o700); err != nil {
		t.Fatal(err)
	}
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	hash := "0123456789abcdef0123456789abcdef01234567"
	plan := "action\tstatus\thash\tqbt_name\tsource\tdestination_dir\tdestination\tmerge_plan\tmerge_sources\treason\n" +
		"delete_qbt_duplicate\tapply\t" + hash + "\tExample S01E12\t/incoming/duplicate.mkv\t/library/Example S01\t/library/Example S01/E12.mkv\tmove=>/library/Old/E01.mkv=>/library/Example S01/E01.mkv|delete=>/library/Old/E02.mkv=>/library/Example S01/E02.mkv\t/library/Old\tmerge aliases\n"
	if err := os.WriteFile(filepath.Join(planDir, "sort_finished_qbt_current_plan.tsv"), []byte(plan), 0o600); err != nil {
		t.Fatal(err)
	}
	resultsPath := filepath.Join(planDir, "sort_finished_qbt_current_results.tsv")
	makefile := "plan-sort-finished-qbt-current:\n\t@printf 'plan refreshed\\n'\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@printf 'hash\\tresult\\tdetail\\n%s\\tdeleted_qbt_duplicate_and_merged\\tverified merge\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS Example S01E12\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	if _, err := d.StartMediaOpsSort(); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		snapshot, err := d.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if snapshot.Run.Status == "running" {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		if snapshot.Run.Status != "completed" || snapshot.Run.Deleted != 1 || snapshot.Run.Failed != 0 || snapshot.PendingSync != 4 {
			t.Fatalf("unexpected merged-delete completion: %+v", snapshot)
		}
		if len(snapshot.Items) != 1 || snapshot.Items[0].State != "deleted" {
			t.Fatalf("merged delete was not marked deleted: %+v", snapshot.Items)
		}
		return
	}
	t.Fatal("sort worker did not finish within the test deadline")
}

func TestStartMediaOpsSortKeepsSuccessfulReceiptWhenHashDisappears(t *testing.T) {
	root := t.TempDir()
	planDir := filepath.Join(root, "state", "media-sort", "sorter")
	if err := os.MkdirAll(planDir, 0o700); err != nil {
		t.Fatal(err)
	}
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	hash := "0123456789abcdef0123456789abcdef01234567"
	planPath := filepath.Join(planDir, "sort_finished_qbt_current_plan.tsv")
	markerPath := filepath.Join(planDir, "first_plan_done")
	resultsPath := filepath.Join(planDir, "sort_finished_qbt_current_results.tsv")
	planRow := "action\tstatus\thash\tqbt_name\tsource\tsource_size\tdestination_dir\tdestination\treason\tcleanup_extras\n" +
		"move\tapply\t" + hash + "\tExample S01E01\t/incoming/e01.mkv\t123\t/media/_as/Example S01\t/media/_as/Example S01/e01.mkv\tverified\t[]\n"
	emptyPlan := "action\tstatus\thash\tqbt_name\tsource\tsource_size\tdestination_dir\tdestination\treason\tcleanup_extras\n"
	printfFormat := func(value string) string {
		value = strings.ReplaceAll(value, "\\", "\\\\")
		value = strings.ReplaceAll(value, "\t", "\\t")
		value = strings.ReplaceAll(value, "\n", "\\n")
		return strings.ReplaceAll(value, "'", "'\\''")
	}
	makefile := "plan-sort-finished-qbt-current:\n" +
		"\t@if test -e '" + markerPath + "'; then printf '" + printfFormat(emptyPlan) + "' > '" + planPath + "'; else printf '" + printfFormat(planRow) + "' > '" + planPath + "'; touch '" + markerPath + "'; fi\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@printf 'hash\\tresult\\tdetail\\n%s\\tmoved_and_qbt_removed\\tqB move verified\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS Example S01E01\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	if _, err := d.StartMediaOpsSort(); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		snapshot, err := d.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if snapshot.Run.Status == "running" {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		if snapshot.Run.Status != "completed" || snapshot.Run.Moved != 1 || snapshot.Run.Held != 0 || snapshot.Run.Failed != 0 {
			t.Fatalf("successful operation was changed after its hash disappeared: %+v", snapshot.Run)
		}
		if len(snapshot.Items) != 1 || snapshot.Items[0].ID != hash || snapshot.Items[0].State != "moved" {
			t.Fatalf("unexpected item after refreshed plan removed its hash: %+v", snapshot.Items)
		}
		return
	}
	t.Fatal("sort worker did not finish within the test deadline")
}

func TestStartMediaOpsSortAllowsDifferentEpisodeCleanupDuringSeasonMerge(t *testing.T) {
	root := t.TempDir()
	planDir := filepath.Join(root, "state", "media-sort", "sorter")
	if err := os.MkdirAll(planDir, 0o700); err != nil {
		t.Fatal(err)
	}
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	hash := "0123456789abcdef0123456789abcdef01234567"
	plan := "action\tstatus\thash\tqbt_name\tsource\tsource_size\tdestination_dir\tdestination\tmerge_count\treason\tcleanup_extras\n" +
		"move_remove_qbt\tapply\t" + hash + "\tFinal Table S01E05\t/incoming/Final.Table.S01E05.mkv\t392\t/media/_es2sort/Final Table S01\t/media/_es2sort/Final Table S01/Final.Table.S01E05.mkv\t11\tconsolidate duplicate season folders\t\"[{\"\"path\"\":\"\"/library/Final.Table.S01E06.720p.mkv\"\",\"\"size\"\":768}]\"\n"
	if err := os.WriteFile(filepath.Join(planDir, "sort_finished_qbt_current_plan.tsv"), []byte(plan), 0o600); err != nil {
		t.Fatal(err)
	}
	resultsPath := filepath.Join(planDir, "sort_finished_qbt_current_results.tsv")
	makefile := "plan-sort-finished-qbt-current:\n\t@printf 'plan ready\\n'\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@printf 'hash\\tresult\\tdetail\\n%s\\tmoved_and_qbt_removed\\tverified qB move\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS Final Table S01E05\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	if _, err := d.StartMediaOpsSort(); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		snapshot, err := d.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if snapshot.Run.Status == "running" {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		if snapshot.Run.Status != "completed" || snapshot.Run.Moved != 1 || snapshot.Run.Held != 0 || snapshot.Run.Failed != 0 {
			t.Fatalf("planned season merge was incorrectly held: %+v items=%+v", snapshot.Run, snapshot.Items)
		}
		return
	}
	t.Fatal("sort worker did not finish within the test deadline")
}

func TestStartMediaOpsSortHoldsConflictingEpisodeCleanupButContinues(t *testing.T) {
	root := t.TempDir()
	planDir := filepath.Join(root, "state", "media-sort", "sorter")
	if err := os.MkdirAll(planDir, 0o700); err != nil {
		t.Fatal(err)
	}
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	safeHash := "0123456789abcdef0123456789abcdef01234567"
	crossHash := "abcdef0123456789abcdef0123456789abcdef01"
	plan := "action\tstatus\thash\tqbt_name\tsource\tsource_size\tdestination_dir\tdestination\treason\tcleanup_extras\n" +
		"move\tapply\t" + crossHash + "\tSheriff Country S02E05\t/incoming/Sheriff.Country.S02E05.mp4\t123\t/media/_ws/Sheriff Country S02\t/media/_ws/Sheriff Country S02/Sheriff.Country.S02E05.mp4\tverified\t\"[{\"\"path\"\":\"\"/library/Sheriff.Country.S02E05.Fire.Country.S05E05.720p.mkv\"\",\"\"size\"\":768}]\"\n" +
		"move\tapply\t" + safeHash + "\tExample S01E01\t/incoming/Example.S01E01.mkv\t123\t/media/_as/Example S01\t/media/_as/Example S01/Example.S01E01.mkv\tverified\t[]\n"
	if err := os.WriteFile(filepath.Join(planDir, "sort_finished_qbt_current_plan.tsv"), []byte(plan), 0o600); err != nil {
		t.Fatal(err)
	}
	resultsPath := filepath.Join(planDir, "sort_finished_qbt_current_results.tsv")
	makefile := "plan-sort-finished-qbt-current:\n\t@printf 'plan ready\\n'\n" +
		"apply-sort-finished-qbt-current:\n\t@false\n" +
		"apply-sort-finished-qbt-current-selected:\n\t@printf 'hash\\tresult\\tdetail\\n%s\\tmoved_and_qbt_removed\\tverified\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS selected\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	if _, err := d.StartMediaOpsSort(); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		snapshot, err := d.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if snapshot.Run.Status == "running" {
			time.Sleep(10 * time.Millisecond)
			continue
		}
		states := make(map[string]mediaops.PlanItem, len(snapshot.Items))
		for _, item := range snapshot.Items {
			states[item.ID] = item
		}
		if snapshot.Run.Moved != 1 || snapshot.Run.Held != 1 || snapshot.Run.Failed != 0 {
			t.Fatalf("unexpected run summary: %+v", snapshot.Run)
		}
		if states[safeHash].State != "moved" || states[crossHash].State != "held" || !strings.Contains(states[crossHash].Reason, "S05E05 conflicts with source S02E05") {
			t.Fatalf("unexpected item outcomes: %+v", snapshot.Items)
		}
		return
	}
	t.Fatal("sort worker did not finish within the test deadline")
}

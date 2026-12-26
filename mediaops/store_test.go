package mediaops

import (
	"database/sql"
	"path/filepath"
	"sync"
	"testing"
)

func TestOpenUsesPowerLossDurableWALSettings(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	var journalMode string
	if err := store.db.QueryRow(`PRAGMA journal_mode`).Scan(&journalMode); err != nil {
		t.Fatal(err)
	}
	if journalMode != "wal" {
		t.Fatalf("journal_mode = %q, want wal", journalMode)
	}

	var synchronous int
	if err := store.db.QueryRow(`PRAGMA synchronous`).Scan(&synchronous); err != nil {
		t.Fatal(err)
	}
	if synchronous != 2 {
		t.Fatalf("synchronous = %d, want FULL (2)", synchronous)
	}
}

func TestProgressSnapshotTracksMovedPendingAndHeld(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	err = store.UpsertPlan(Run{ID: "run-1", Task: "qbt-sort", Status: "running"}, []PlanItem{
		{ID: "hash-1", Title: "Example S01E01", State: "pending", SourcePath: "/incoming/e01.mkv", DestinationPath: "/library/Example S01/e01.mkv", Category: "_as-new", SizeBytes: 100},
		{ID: "hash-2", Title: "Unmapped title", State: "held", Reason: "unmapped", SizeBytes: 200},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateItem("run-1", "hash-1", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordMove("run-1", "hash-1", "/incoming/e01.mkv", "/library/Example S01/e01.mkv"); err != nil {
		t.Fatal(err)
	}

	snapshot, err := store.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.ID != "run-1" || snapshot.Run.Total != 2 || snapshot.Run.Moved != 1 || snapshot.Run.Held != 1 {
		t.Fatalf("unexpected run summary: %+v", snapshot.Run)
	}
	states := make(map[string]string, len(snapshot.Items))
	for _, item := range snapshot.Items {
		states[item.ID] = item.State
	}
	if len(snapshot.Items) != 2 || states["hash-1"] != "moved" || states["hash-2"] != "held" {
		t.Fatalf("unexpected items: %+v", snapshot.Items)
	}
}

func TestProgressPlanUpdatePreservesAppliedState(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	item := PlanItem{ID: "hash-1", Title: "Example", State: "pending", SourcePath: "/a", DestinationPath: "/b", SizeBytes: 10}
	if err := store.UpsertPlan(Run{ID: "run-1", Task: "qbt-sort", Status: "running"}, []PlanItem{item}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateItem("run-1", "hash-1", "moved", "", ""); err != nil {
		t.Fatal(err)
	}
	item.State = "pending"
	if err := store.UpsertPlan(Run{ID: "run-1", Task: "qbt-sort", Status: "running"}, []PlanItem{item}); err != nil {
		t.Fatal(err)
	}
	snapshot, err := store.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.Moved != 1 || snapshot.Run.Pending != 0 {
		t.Fatalf("plan refresh regressed applied state: %+v", snapshot.Run)
	}
}

func TestRunSnapshotIncludesLiveActivity(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	if err := store.StartRun(Run{ID: "run-live", Task: "qbt-sort", Status: "running", Phase: "planning"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRun("run-live", Run{Status: "running", Phase: "applying", CurrentItem: "Example S01E02", Activity: "qB move started"}); err != nil {
		t.Fatal(err)
	}
	snapshot, err := store.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.Phase != "applying" || snapshot.Run.CurrentItem != "Example S01E02" || snapshot.Run.Activity != "qB move started" {
		t.Fatalf("live activity missing from snapshot: %+v", snapshot.Run)
	}
}

func TestRunActivityUpdatePreservesExistingError(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	if err := store.StartRun(Run{ID: "run-error", Task: "qbt-sort", QueueName: "qbt-sort", Status: "running", Phase: "planning"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRun("run-error", Run{Status: "running", Phase: "planning", LastError: "previous diagnostic"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRunActivity("run-error", Run{Status: "running", Phase: "planning", Activity: "Still planning"}); err != nil {
		t.Fatal(err)
	}

	snapshot, err := store.SnapshotForRun("run-error")
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.LastError != "previous diagnostic" || len(snapshot.Steps) != 1 || snapshot.Steps[0].LastError != "previous diagnostic" || snapshot.Steps[0].Activity != "Still planning" {
		t.Fatalf("activity update lost error or timeline detail: run=%+v steps=%+v", snapshot.Run, snapshot.Steps)
	}
}

func TestRunSnapshotTracksPhaseTimeline(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	if err := store.StartRun(Run{ID: "run-timeline", Task: "completed-qbt-sort", Status: "running", Phase: "planning", Activity: "Reading qBittorrent"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRun("run-timeline", Run{Status: "running", Phase: "applying", CurrentItem: "Example S01E01", Activity: "Moving through qBittorrent"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRun("run-timeline", Run{Status: "running", Phase: "verifying", CurrentItem: "Example S01E01", Activity: "Checking destination"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRun("run-timeline", Run{Status: "completed", Phase: "completed", Activity: "Sort pass finished"}); err != nil {
		t.Fatal(err)
	}

	snapshot, err := store.SnapshotForRun("run-timeline")
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Steps) != 3 {
		t.Fatalf("timeline has %d steps, want planning/applying/verifying: %+v", len(snapshot.Steps), snapshot.Steps)
	}
	wantPhases := []string{"planning", "applying", "verifying"}
	for index, phase := range wantPhases {
		step := snapshot.Steps[index]
		if step.Phase != phase || step.Status != "completed" || step.ElapsedMS < 0 || step.FinishedAt.IsZero() {
			t.Fatalf("step %d = %+v, want completed %s step with duration", index, step, phase)
		}
	}
}

func TestOpenClosesInterruptedRunStep(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.StartRun(Run{ID: "run-interrupted-step", Task: "qbt-sort", QueueName: "qbt-sort", Status: "running", Phase: "planning", Activity: "Reading current state"}); err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}

	store, err = Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	snapshot, err := store.SnapshotForRun("run-interrupted-step")
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.Status != "interrupted" || len(snapshot.Steps) != 1 {
		t.Fatalf("recovered run or timeline missing: run=%+v steps=%+v", snapshot.Run, snapshot.Steps)
	}
	if snapshot.Steps[0].Status != "interrupted" || snapshot.Steps[0].FinishedAt.IsZero() {
		t.Fatalf("active phase was not closed as interrupted: %+v", snapshot.Steps[0])
	}
	if len(snapshot.Queues) != 1 || snapshot.Queues[0].Name != "qbt-sort" || snapshot.Queues[0].Interrupted != 1 {
		t.Fatalf("queue summary omitted interrupted run: %+v", snapshot.Queues)
	}
}

func TestDurableQueuesPersistIndependentLanesAndDeduplicateActiveTasks(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	sortRun, created, err := store.EnqueueRunUnique(Run{ID: "sort-1", QueueName: "qbt-sort", Task: "completed-qbt-sort", Priority: 10})
	if err != nil || !created || sortRun.Status != "queued" {
		t.Fatalf("sort enqueue = %+v created=%t err=%v", sortRun, created, err)
	}
	duplicate, created, err := store.EnqueueRunUnique(Run{ID: "sort-duplicate", QueueName: "qbt-sort", Task: "completed-qbt-sort"})
	if err != nil || created || duplicate.ID != sortRun.ID {
		t.Fatalf("active sort dedupe = %+v created=%t err=%v", duplicate, created, err)
	}
	syncRun, created, err := store.EnqueueRunUnique(Run{ID: "sync-1", QueueName: "index-sync", Task: "index-sync"})
	if err != nil || !created || syncRun.Status != "queued" {
		t.Fatalf("index sync enqueue = %+v created=%t err=%v", syncRun, created, err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}

	store, err = Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	claimedSync, ok, err := store.ClaimNextRun("index-sync")
	if err != nil || !ok || claimedSync.ID != syncRun.ID || claimedSync.Status != "running" {
		t.Fatalf("index sync claim = %+v ok=%t err=%v", claimedSync, ok, err)
	}
	claimedSort, ok, err := store.ClaimNextRun("qbt-sort")
	if err != nil || !ok || claimedSort.ID != sortRun.ID || claimedSort.Status != "running" {
		t.Fatalf("qB sort claim = %+v ok=%t err=%v", claimedSort, ok, err)
	}
	if _, ok, err := store.ClaimNextRun("qbt-sort"); err != nil || ok {
		t.Fatalf("unexpected second qB sort claim: ok=%t err=%v", ok, err)
	}

	snapshot, err := store.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	queues := make(map[string]QueueStatus, len(snapshot.Queues))
	for _, queue := range snapshot.Queues {
		queues[queue.Name] = queue
	}
	if queues["qbt-sort"].Running != 1 || queues["index-sync"].Running != 1 {
		t.Fatalf("independent queue states missing from snapshot: %+v", snapshot.Queues)
	}
	if len(snapshot.Runs) != 2 {
		t.Fatalf("recent run queue omitted tasks: %+v", snapshot.Runs)
	}
}

func TestIntegrityQueuePersistsItemsDeduplicatesPassedIdentitiesAndResumesInPlace(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	items := []PlanItem{
		{ID: "file-a", Title: "A.mkv", State: "pending", SourcePath: "/library/A.mkv", SizeBytes: 10, FileModifiedAt: 1000},
		{ID: "file-b", Title: "B.mkv", State: "pending", SourcePath: "/library/B.mkv", SizeBytes: 20, FileModifiedAt: 2000},
	}
	run, created, err := store.EnqueueRunWithItemsUnique(Run{ID: "integrity-1", Task: "full-video-decode", QueueName: "integrity-check"}, items)
	if err != nil || !created || run.Status != "queued" {
		t.Fatalf("integrity enqueue=%+v created=%t err=%v", run, created, err)
	}
	duplicate, created, err := store.EnqueueRunWithItemsUnique(Run{ID: "integrity-duplicate", Task: "full-video-decode", QueueName: "integrity-check"}, items)
	if err != nil || created || duplicate.ID != run.ID {
		t.Fatalf("active integrity dedupe=%+v created=%t err=%v", duplicate, created, err)
	}
	if err := store.UpdateItem(run.ID, "file-a", "verified", "", ""); err != nil {
		t.Fatal(err)
	}
	if _, claimed, err := store.ClaimNextRun("integrity-check"); err != nil || !claimed {
		t.Fatalf("claim integrity run: claimed=%t err=%v", claimed, err)
	}
	if err := store.UpdateItem(run.ID, "file-b", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}

	store, err = Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	recovered, resumed, err := store.ResumeInterruptedRun("integrity-check", "full-video-decode")
	if err != nil || !resumed || recovered.ID != run.ID || recovered.Status != "queued" {
		t.Fatalf("resumed run=%+v resumed=%t err=%v", recovered, resumed, err)
	}
	snapshot, err := store.SnapshotForRun(run.ID)
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.Total != 2 || snapshot.Run.Verified != 1 || snapshot.Run.Pending != 1 {
		t.Fatalf("resumed integrity progress=%+v", snapshot.Run)
	}
	states := map[string]string{}
	for _, item := range snapshot.Items {
		states[item.ID] = item.State
	}
	if states["file-a"] != "verified" || states["file-b"] != "pending" {
		t.Fatalf("resumed item states=%v", states)
	}
}

func TestInterruptedSortRunIsRequeuedExactlyOnceAfterRestart(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.StartRun(Run{
		ID: "sort-before-restart", Task: "completed-qbt-sort", QueueName: "qbt-sort",
		Status: "running", Phase: "applying",
	}); err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}

	store, err = Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	recovered, created, err := store.RequeueInterruptedRun("qbt-sort", "completed-qbt-sort", "sort-after-restart")
	if err != nil || !created || recovered.Status != "queued" || recovered.ID != "sort-after-restart" {
		t.Fatalf("recovered run = %+v created=%t err=%v", recovered, created, err)
	}
	duplicate, created, err := store.RequeueInterruptedRun("qbt-sort", "completed-qbt-sort", "sort-after-restart-duplicate")
	if err != nil || created || duplicate.ID != recovered.ID {
		t.Fatalf("duplicate recovery = %+v created=%t err=%v", duplicate, created, err)
	}
	snapshot, err := store.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Runs) != 2 || snapshot.Queues[0].Queued != 1 {
		t.Fatalf("recovery snapshot = %+v", snapshot)
	}
}

func TestConcurrentEnqueueDeduplicatesOneActiveLaneTask(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	const workers = 16
	var wait sync.WaitGroup
	results := make(chan struct {
		run     Run
		created bool
		err     error
	}, workers)
	for index := 0; index < workers; index++ {
		wait.Add(1)
		go func(index int) {
			defer wait.Done()
			run, created, err := store.EnqueueRunUnique(Run{
				ID: "concurrent-" + string(rune('a'+index)), QueueName: "qbt-sort", Task: "completed-qbt-sort",
			})
			results <- struct {
				run     Run
				created bool
				err     error
			}{run, created, err}
		}(index)
	}
	wait.Wait()
	close(results)
	createdCount := 0
	var firstID string
	for result := range results {
		if result.err != nil {
			t.Fatal(result.err)
		}
		if result.created {
			createdCount++
		}
		if firstID == "" {
			firstID = result.run.ID
		} else if firstID != result.run.ID {
			t.Fatalf("concurrent enqueue returned multiple run IDs: %q and %q", firstID, result.run.ID)
		}
	}
	if createdCount != 1 {
		t.Fatalf("created %d active runs, want exactly one", createdCount)
	}
	snapshot, err := store.Snapshot()
	if err != nil || len(snapshot.Runs) != 1 || snapshot.Queues[0].Queued != 1 {
		t.Fatalf("concurrent queue snapshot = %+v err=%v", snapshot, err)
	}
}

func TestRecordDeleteQueuesPathIndexRemoval(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(Run{ID: "run-delete", Task: "qbt-sort", Status: "running"}, []PlanItem{
		{ID: "hash-del", Title: "Duplicate", State: "pending", SourcePath: "/incoming/duplicate.mkv"},
	}); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordDelete("run-delete", "hash-del", "/incoming/duplicate.mkv"); err != nil {
		t.Fatal(err)
	}
	deletes, err := store.PendingDeletes(10)
	if err != nil || len(deletes) != 1 || deletes[0].SourcePath != "/incoming/duplicate.mkv" {
		t.Fatalf("pending deletes=%+v err=%v", deletes, err)
	}
	snapshot, err := store.Snapshot()
	if err != nil || snapshot.Run.Deleted != 1 || snapshot.PendingSync != 1 {
		t.Fatalf("snapshot=%+v err=%v", snapshot, err)
	}
	if err := store.MarkDeletesIndexed(deletes); err != nil {
		t.Fatal(err)
	}
	snapshot, err = store.Snapshot()
	if err != nil || snapshot.PendingSync != 0 {
		t.Fatalf("after sync snapshot=%+v err=%v", snapshot, err)
	}
}

func TestRecordMoveKeepsDestinationScopeForIncrementalIndexRefresh(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(Run{ID: "run-move", Task: "qbt-sort", Status: "running"}, []PlanItem{
		{ID: "hash-move", Title: "Example", State: "pending", SourcePath: "/incoming/e01.mkv", DestinationPath: "/library/Example/e01.mkv", DestinationScope: "/library/Example"},
	}); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordMove("run-move", "hash-move", "/incoming/e01.mkv", "/library/Example/e01.mkv"); err != nil {
		t.Fatal(err)
	}
	moves, err := store.PendingMoves(10)
	if err != nil || len(moves) != 1 || moves[0].DestinationScope != "/library/Example" {
		t.Fatalf("pending moves=%+v err=%v", moves, err)
	}
}

func TestRecordMergedDuplicateQueuesEveryChangedPathForIndexSync(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	const runID = "run-merge"
	const itemID = "hash-merge"
	if err := store.UpsertPlan(Run{ID: runID, Task: "qbt-sort", Status: "running"}, []PlanItem{{
		ID: itemID, Title: "Example S01E12", State: "pending", SourcePath: "/incoming/duplicate.mkv",
	}}); err != nil {
		t.Fatal(err)
	}
	changes := []PathChange{
		{SourcePath: "/library/Old/E01.mkv", DestinationPath: "/library/Example S01/E01.mkv", DestinationScope: "/library/Example S01"},
		{SourcePath: "/library/Old/E02.mkv", DestinationScope: "/library/Example S01"},
		{SourcePath: "/library/Old", DestinationPath: "/library/Example S01", DestinationScope: "/library/Example S01"},
	}
	if err := store.RecordDeleteAndPathChanges(runID, itemID, "/incoming/duplicate.mkv", changes); err != nil {
		t.Fatal(err)
	}
	moves, err := store.PendingMoves(10)
	if err != nil || len(moves) != len(changes) {
		t.Fatalf("pending path changes=%+v err=%v", moves, err)
	}
	deletes, err := store.PendingDeletes(10)
	if err != nil || len(deletes) != 1 || deletes[0].SourcePath != "/incoming/duplicate.mkv" {
		t.Fatalf("pending delete=%+v err=%v", deletes, err)
	}
	snapshot, err := store.Snapshot()
	if err != nil || snapshot.Run.Deleted != 1 || snapshot.PendingSync != 4 {
		t.Fatalf("snapshot=%+v err=%v", snapshot, err)
	}
	if err := store.MarkMovesIndexed(moves); err != nil {
		t.Fatal(err)
	}
	if err := store.MarkDeletesIndexed(deletes); err != nil {
		t.Fatal(err)
	}
	snapshot, err = store.Snapshot()
	if err != nil || snapshot.PendingSync != 0 {
		t.Fatalf("after sync snapshot=%+v err=%v", snapshot, err)
	}
}

func TestOpenMigratesDestinationScopeColumns(t *testing.T) {
	path := filepath.Join(t.TempDir(), "legacy.sqlite")
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.Exec(`CREATE TABLE media_ops_runs (id TEXT PRIMARY KEY, task TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE media_ops_items (run_id TEXT NOT NULL, item_id TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL, source_path TEXT NOT NULL DEFAULT '', destination_path TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '', size_bytes INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (run_id, item_id));
CREATE TABLE media_ops_moves (run_id TEXT NOT NULL, item_id TEXT NOT NULL, source_path TEXT NOT NULL, destination_path TEXT NOT NULL, indexed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, PRIMARY KEY (run_id, item_id));`)
	if err != nil {
		t.Fatal(err)
	}
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	for table := range map[string]struct{}{"media_ops_items": {}, "media_ops_moves": {}} {
		rows, err := store.db.Query(`PRAGMA table_info(` + table + `)`)
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for rows.Next() {
			var cid, notNull, primaryKey int
			var name, dataType string
			var defaultValue any
			if err := rows.Scan(&cid, &name, &dataType, &notNull, &defaultValue, &primaryKey); err != nil {
				_ = rows.Close()
				t.Fatal(err)
			}
			found = found || name == "destination_scope"
		}
		if err := rows.Close(); err != nil {
			t.Fatal(err)
		}
		if !found {
			t.Fatalf("%s missing migrated destination_scope", table)
		}
	}
}

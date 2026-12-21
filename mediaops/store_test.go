package mediaops

import (
	"database/sql"
	"path/filepath"
	"testing"
)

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

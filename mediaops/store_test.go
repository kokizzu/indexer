package mediaops

import (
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

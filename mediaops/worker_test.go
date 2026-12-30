package mediaops

import (
	"os"
	"path/filepath"
	"testing"
)

func TestArrivalBacklog(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	const lane = "arrival-check-abcdef1234567890"
	const task = "arrival-decode"
	add := func(id string, files ...string) bool {
		t.Helper()
		var items []PlanItem
		for _, file := range files {
			items = append(items, PlanItem{ID: file, State: "pending"})
		}
		_, created, err := s.EnqueueRunWithItemsUnique(Run{ID: id, QueueName: lane, Task: task}, items)
		if err != nil {
			t.Fatal(err)
		}
		return created
	}
	if !add("first", "E03") {
		t.Fatal("first arrival rejected")
	}
	if err := s.ClaimWorkerRun(lane, task, "first"); err != nil {
		t.Fatal(err)
	}
	if !add("second", "E01", "E02") {
		t.Fatal("disjoint arrivals must queue behind active E03")
	}
	if add("overlap", "E04", "E03") || add("queued", "E02") {
		t.Fatal("duplicate active item scheduled")
	}
	if err := s.ClaimWorkerRun(lane, task, "second"); err == nil {
		t.Fatal("two workers claimed the same volume")
	}
	if err := s.UpdateRun("first", Run{Status: "completed", Phase: "completed"}); err != nil {
		t.Fatal(err)
	}
	if err := s.ClaimWorkerRun(lane, task, "second"); err != nil {
		t.Fatal(err)
	}
	if err := s.RecoverArrivalClaim(lane, "second"); err != nil {
		t.Fatal(err)
	}
	if add("interrupted", "E01") {
		t.Fatal("interrupted arrival lost its claim")
	}
}

func TestRecoverArrivalClaim(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	for _, id := range []string{"arrival-check", "arrival-check-abcdef1234567890", "integrity-check"} {
		one, two := id+"-one", id+"-two"
		if _, created, err := s.EnqueueRunWithItemsUnique(Run{ID: id, QueueName: id, Task: "arrival-decode"}, []PlanItem{{ID: one, State: "pending"}, {ID: two, State: "pending"}}); err != nil || !created {
			t.Fatalf("enqueue %s: created=%t err=%v", id, created, err)
		}
		if err := s.ClaimWorkerRun(id, "arrival-decode", id); err != nil {
			t.Fatal(err)
		}
		if err := s.UpdateItem(id, one, "running", "", ""); err != nil {
			t.Fatal(err)
		}
		if err := s.UpdateItem(id, two, "verified", "", ""); err != nil {
			t.Fatal(err)
		}
		if err := s.RecoverArrivalClaim(id, id); err != nil {
			t.Fatal(err)
		}
		snap, err := s.SnapshotForRun(id)
		if err != nil || snap.Run.Verified != 1 || (id != "integrity-check" && snap.Run.Pending != 1) || (id == "integrity-check" && snap.Run.Running != 1) {
			t.Fatalf("bad recovery %+v %v", snap.Run, err)
		}
	}
}

func TestAttachWorkerLeavesScanRunning(t *testing.T) {
	path := filepath.Join(t.TempDir(), "live #1.sqlite")
	if w, err := AttachWorker(path); err == nil {
		w.Close()
		t.Fatal("attached to missing database")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("worker created database")
	}
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	item := PlanItem{ID: "same", Title: "one", State: "pending", SourcePath: "/one"}
	if _, _, err := s.EnqueueRunWithItemsUnique(Run{ID: "scan", QueueName: "integrity-check", Task: "full-video-decode"}, []PlanItem{item}); err != nil {
		t.Fatal(err)
	}
	if _, ok, err := s.ClaimNextRun("integrity-check"); err != nil || !ok {
		t.Fatalf("claim: %v %v", ok, err)
	}
	if err := s.UpdateItem("scan", item.ID, "running", "", ""); err != nil {
		t.Fatal(err)
	}
	w, err := AttachWorker(path)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	if _, _, err := w.EnqueueRunWithItemsUnique(Run{ID: "late", QueueName: "arrivals", Task: "decode"}, []PlanItem{{ID: "late-file", State: "pending", Title: "late"}}); err != nil {
		t.Fatal(err)
	}
	if w.ClaimWorkerRun("arrivals", "decode", "scan") == nil {
		t.Fatal("claimed another queue")
	}
	if err := w.ClaimWorkerRun("arrivals", "decode", "late"); err != nil {
		t.Fatal(err)
	}
	if w.ClaimWorkerRun("arrivals", "decode", "late") == nil {
		t.Fatal("double claim")
	}
	for id, want := range map[string]bool{"same": true, "new": false} {
		if got, err := w.ActiveItem(id); err != nil || got != want {
			t.Fatalf("active %s: %v %v", id, got, err)
		}
	}
	snap, err := s.SnapshotForRun("scan")
	if err != nil || snap.Run.Status != "running" || snap.Run.Running != 1 {
		t.Fatalf("live scan disturbed: %+v %v", snap.Run, err)
	}
	if err := w.UpdateItem("late", "late-file", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	// Simulate the service reopening the database after power loss.
	restarted, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer restarted.Close()
	if err := w.ClaimWorkerRun("arrivals", "decode", "late"); err != nil {
		t.Fatal(err)
	}
	items, err := w.PendingItems("late")
	if err != nil || len(items) != 1 || items[0].ID != "late-file" {
		t.Fatalf("lost pending selection: %v %v", items, err)
	}
}

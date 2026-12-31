package mediaops

import (
	"os"
	"path/filepath"
	"testing"
)

func TestGrowingIntegrityCoverage(t *testing.T) {
	for _, tc := range []struct {
		from, to string
		ok       bool
	}{
		{"1060-1061,1067,1158-1224of_", "1060-1061,1067,1158-1225of_", true},
		{"1060-1061,1067,1158-1224of_", "1060-1061,1158-1228of_", false},
		{"-48,50of_", "-48,50,54of_", true},
		{"2-2,4-8of_", "8of_", true},
		{"2-2of_", "3of_", true},
		{"5of10E", "6of10E", true},
		{"5of10E", "6of11E", false},
		{"5of10E", "11of10E", false},
		{"3of_", "4of6E", true},
		{"12E", "13E", true},
		{"7-7,13of_", "-7,13of_", true},
		{"7,13of_", "-7,13of_", false},
		{"3of_", "1-3,3-4of_", false},
		{"3of_", "4-1of_", false},
		{"3of_", "-3,of_", false},
		{"3of_", "1-3of_", false},
	} {
		if growingCoverage("/a/Show ["+tc.from+"w0]", "/a/Show ["+tc.to+"w0]") != tc.ok {
			t.Errorf("%s -> %s: expected %v", tc.from, tc.to, tc.ok)
		}
	}
}

func TestIndexedIntegrityMarker(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	const id = "external-path-1234"
	const src = "/library/Series S01 [26of_w0]=check"
	const dst = "/library/Series S01 [27of_w0]=check"
	run := Run{ID: id, Task: "external-path-change", QueueName: "index-sync", Status: "completed"}
	if err := s.UpsertPlan(run, []PlanItem{{ID: "reconcile", State: "pending", SourcePath: src, DestinationPath: dst}}); err != nil {
		t.Fatal(err)
	}
	if err := s.RecordMoveScoped(id, "reconcile", src, dst, dst); err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.IndexedIntegrityMarker(id, src); err == nil {
		t.Fatal("unindexed move accepted")
	}
	moves, err := s.PendingMoves(2)
	if err != nil || len(moves) != 1 {
		t.Fatal(moves, err)
	}
	if err := s.MarkMovesIndexed(moves); err != nil {
		t.Fatal(err)
	}
	if got, when, err := s.IndexedIntegrityMarker(id, src); err != nil || got != dst || when.IsZero() {
		t.Fatal(got, when, err)
	}
	for _, scope := range []string{"/other", "/library"} {
		if _, err := s.db.Exec("UPDATE media_ops_moves SET destination_scope=?", scope); err != nil {
			t.Fatal(err)
		}
		if _, _, err := s.IndexedIntegrityMarker(id, src); (err == nil) != (scope == "/library") {
			t.Fatal(scope, err)
		}
	}
	if _, _, err := s.IndexedIntegrityMarker(id, dst); err == nil {
		t.Fatal("wrong source accepted")
	}
	for _, bad := range []string{"/library/Other S01 [27of_w0]=check", "/library/Series S01 [25of_w0]=check", dst + "=unc"} {
		if _, err := s.db.Exec("UPDATE media_ops_moves SET destination_path=?,destination_scope=?", bad, bad); err != nil {
			t.Fatal(err)
		}
		if _, _, err := s.IndexedIntegrityMarker(id, src); err == nil {
			t.Fatal("unsafe marker change", bad)
		}
	}
}

func TestIndexedSeasonPromotion(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	const id = "external-path-promotion"
	const src = "/library/_as-new/Ao no Hako, Blue Box S02 2026 [11of12Ew0]"
	const dst = "/library/_as/Ao no Hako, Blue Box S02 2026 [12Ew0]"
	run := Run{ID: id, Task: "external-path-change", QueueName: "index-sync", Status: "completed"}
	if err := s.UpsertPlan(run, []PlanItem{{ID: "reconcile", State: "pending", SourcePath: src, DestinationPath: dst}}); err != nil {
		t.Fatal(err)
	}
	if err := s.RecordMoveScoped(id, "reconcile", src, dst, dst); err != nil {
		t.Fatal(err)
	}
	moves, err := s.PendingMoves(2)
	if err != nil || len(moves) != 1 {
		t.Fatal(moves, err)
	}
	if err := s.MarkMovesIndexed(moves); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		from, to string
		ok       bool
	}{
		{src, dst, true},
		{"/library/_ws2sort/Blue Lights S02 [1-1,3-6of_w0]", "/library/_ws/Blue Lights S02 [6Ew0]", true},
		{"/library/_as-new/Show [12of_w0]=check", "/library/_as/Show [12Ew0]", true},
		{src, "/library/_as/Ao no Hako, Blue Box S02 2026 [13Ew0]", false},
		{src, "/library/_as/Ao no Hako, Blue Box S01 2026 [12Ew0]", false},
		{src, dst + "=raw", false},
		{src, dst + "=unc", false},
		{"/library/_as-new/Show [13-13of_w0]", "/library/_as/Show [12Ew0]", false},
		{"/library/_as-new/Show [12of_w0]", "/library/_ws/Show [12Ew0]", false},
		{"/library/_as-new/Show [12of_w0]", "/other/_as/Show [12Ew0]", false},
		{"/library/_as-new/Show [12of_w0]", "/library/_as/Show [1-12Ew0]", false},
	} {
		if _, err := s.db.Exec("UPDATE media_ops_moves SET source_path=?,destination_path=?,destination_scope=?", tc.from, tc.to, tc.to); err != nil {
			t.Fatal(err)
		}
		if _, _, err := s.IndexedIntegrityMarker(id, tc.from); (err == nil) != tc.ok {
			t.Errorf("%s -> %s: expected %v, error %v", tc.from, tc.to, tc.ok, err)
		}
	}
	scan := Run{ID: "scan", Task: "full-video-decode", QueueName: "integrity-check"}
	old := PlanItem{ID: "before", SourcePath: src + "/E01.mkv", State: "pending", SizeBytes: 123, FileModifiedAt: 456}
	if _, _, err := s.EnqueueRunWithItemsUnique(scan, []PlanItem{old}); err != nil {
		t.Fatal(err)
	}
	next := old
	next.ID, next.SourcePath = "after", dst+"/E01.mkv"
	changes := []IntegrityRename{{Before: old, After: next}}
	if err := s.FollowIntegrityRenames(changes); err == nil {
		t.Fatal("ordinary rename accepted an unreviewed promotion")
	}
	if _, err := s.db.Exec("DROP TABLE media_ops_integrity_alias"); err != nil {
		t.Fatal(err)
	}
	if err := s.RepairIntegrityRenames(scan.ID, changes); err != nil {
		t.Fatal(err)
	}
	if got, err := s.ClaimIntegrityItem(scan.ID, old); err != nil || got.ID != old.ID || got.SourcePath != next.SourcePath {
		t.Fatalf("claim after repair: %+v %v", got, err)
	}
}

func TestArrivalResumeUnclaimed(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	const lane, task = "arrival-check-abcdef1234567890", "arrival-decode"
	item := PlanItem{ID: "E13", State: "pending", SizeBytes: 123, FileModifiedAt: 456}
	for _, id := range []string{"old", "new"} {
		if _, created, err := s.EnqueueRunWithItemsUnique(Run{ID: id, QueueName: lane, Task: task}, []PlanItem{item}); err != nil || !created {
			t.Fatal(id, err)
		}
		if id == "new" && s.ClaimWorkerRun(lane, task, "old") == nil {
			t.Fatal("resumed despite overlapping queue")
		}
		if err := s.ClaimWorkerRun(lane, task, id); err != nil {
			t.Fatal(err)
		}
		if err := s.UpdateRun(id, Run{Status: "partial", Phase: "completed", LastError: "E13: could not persist running state: sql: no rows in result set"}); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.ClaimWorkerRun(lane, task, "new"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ClaimIntegrityItem("new", item); err != nil {
		t.Fatal(err)
	}
}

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
	episode := PlanItem{ID: "E03"}
	if _, err := s.ClaimIntegrityItem("first", episode); err == nil {
		t.Fatal("arrival claimed before worker acquired lane")
	}
	if err := s.ClaimWorkerRun(lane, task, "first"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ClaimIntegrityItem("first", episode); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ClaimIntegrityItem("first", episode); err == nil {
		t.Fatal("arrival claimed twice")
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

func TestPriorityOnPreUpgradeStore(t *testing.T) {
	path := filepath.Join(t.TempDir(), "ops.sqlite")
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	run := Run{ID: "scan", QueueName: "integrity-check", Task: "full-video-decode"}
	items := []PlanItem{{ID: "busy", State: "pending"}, {ID: "next", State: "pending"}}
	if _, _, err := s.EnqueueRunWithItemsUnique(run, items); err != nil {
		t.Fatal(err)
	}
	if _, ok, err := s.ClaimNextRun(run.QueueName); err != nil || !ok {
		t.Fatalf("claim: %v %v", ok, err)
	}
	if err := s.UpdateItem(run.ID, "busy", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("DROP TABLE media_ops_integrity_priority"); err != nil {
		t.Fatal(err)
	}
	w, err := AttachWorker(path)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	ids := []string{"next"}
	if _, err := w.PrioritizeIntegrity(run.ID, ids, false); err != nil {
		t.Fatal(err)
	}
	if _, err := w.PrioritizeIntegrity(run.ID, []string{"next", "busy"}, true); err == nil {
		t.Fatal("accepted active claim")
	}
	var tables int
	if err := s.db.QueryRow("SELECT count(*) FROM sqlite_master WHERE name='media_ops_integrity_priority'").Scan(&tables); err != nil || tables != 0 {
		t.Fatalf("preview or rejected batch changed schema: %d %v", tables, err)
	}
	for range 2 {
		if _, err := w.PrioritizeIntegrity(run.ID, ids, true); err != nil {
			t.Fatal(err)
		}
	}
	if got, err := s.IntegrityPriorities(run.ID); err != nil || len(got) != 1 || got[0] != "next" {
		t.Fatalf("saved priorities %v: %v", got, err)
	}
	if snap, err := s.SnapshotForRun(run.ID); err != nil || snap.Run.Running != 1 || snap.Run.Pending != 1 {
		t.Fatalf("scan disturbed: %+v %v", snap.Run, err)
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

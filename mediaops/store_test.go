package mediaops

import (
	"bytes"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"path/filepath"
	"sync"
	"testing"
	"time"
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

func TestQueueItemStatsReportCountsDurationsAndFFmpegSpeed(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	items := []PlanItem{
		{ID: "item-100", Title: "Item 100", State: "pending", SizeBytes: 1 << 20},
		{ID: "item-200", Title: "Item 200", State: "pending", SizeBytes: 1 << 20},
		{ID: "item-300", Title: "Item 300", State: "pending", SizeBytes: 1 << 20},
		{ID: "item-live", Title: "Live decode", State: "pending", SizeBytes: 1 << 20},
		{ID: "item-held", Title: "Held item", State: "held", SizeBytes: 1 << 20},
	}
	if err := store.UpsertPlan(Run{ID: "sort-metrics", Task: "completed-qbt-sort", QueueName: "qbt-sort", Status: "running"}, items); err != nil {
		t.Fatal(err)
	}
	for index, item := range items[:3] {
		if err := store.UpdateItem("sort-metrics", item.ID, "running", "", ""); err != nil {
			t.Fatal(err)
		}
		if err := store.UpdateItem("sort-metrics", item.ID, "moved", "", ""); err != nil {
			t.Fatal(err)
		}
		if _, err := store.db.Exec(`UPDATE media_ops_items SET elapsed_ms=? WHERE run_id=? AND item_id=?`, int64((index+1)*100), "sort-metrics", item.ID); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.UpdateItem("sort-metrics", "item-live", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateItemProgress("sort-metrics", "item-live",
		"FULL DECODE PROGRESS 50% time=60s speed=2.4x /library/live.mkv", 60, 2.4); err != nil {
		t.Fatal(err)
	}

	snapshot, err := store.SnapshotForRun("sort-metrics")
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Queues) != 1 {
		t.Fatalf("queues = %+v, want one queue", snapshot.Queues)
	}
	queue := snapshot.Queues[0]
	if queue.CurrentItems != 1 || queue.LifetimeItems != 5 || queue.FinishedItems != 4 || queue.Past24Items != 4 {
		t.Fatalf("queue item counts = %+v", queue)
	}
	if queue.TimingSamples != 3 || queue.MinElapsedMS != 100 || queue.MedianElapsedMS != 200 || queue.AverageElapsedMS != 200 || queue.MaxElapsedMS != 300 {
		t.Fatalf("queue duration summary = %+v", queue)
	}
	if queue.CurrentItem != "Live decode" || queue.CurrentFFmpegSpeedX != 2.4 || queue.CurrentMediaSeconds != 60 {
		t.Fatalf("queue live throughput = %+v", queue)
	}
}

func TestRecoverDefaultLaneFromOwningRun(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, lane := range []string{"qbt-sort", "default"} {
		if err := store.UpsertPlan(Run{ID: lane, Task: "sort", QueueName: lane, Status: "completed"},
			[]PlanItem{{ID: "one", State: "moved"}}); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := store.db.Exec("UPDATE media_ops_items SET queue_name='default'"); err != nil {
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
	snapshot, err := store.Snapshot()
	if err != nil || len(snapshot.Queues) != 2 {
		t.Fatalf("recovered queues: %+v err=%v", snapshot.Queues, err)
	}
	for _, queue := range snapshot.Queues {
		if queue.LifetimeItems != 1 || queue.FinishedItems != 1 {
			t.Fatalf("bad attribution: %+v", queue)
		}
	}
}

func TestDecodeSampleDuringWriterContention(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(Run{ID: "live", QueueName: "arrival-check", Task: "arrival-decode", Status: "running"},
		[]PlanItem{{ID: "one", State: "running", Title: "Episode 13"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec("PRAGMA busy_timeout=0"); err != nil {
		t.Fatal(err)
	}
	writer, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if _, err := writer.Exec("BEGIN IMMEDIATE"); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateItemProgress("live", "one", "waiting for decode slot", 0, 0); err == nil {
		t.Fatal("lost mandatory start progress")
	}
	if err := store.UpdateItemProgress("live", "one", "FULL DECODE PROGRESS 13% time=708s speed=5.47x", 708, 5.47); err != nil {
		t.Fatalf("transient progress contention would cancel the decoder: %v", err)
	}
	for _, notice := range []string{"PASS", "CACHED", "VERIFIED"} {
		line := "FULL DECODE " + notice + " /library/Episode 13.mkv"
		if err := store.UpdateItemProgress("live", "one", line, 0, 0); err != nil {
			t.Errorf("%s notification would discard the completed decode: %v", notice, err)
		}
	}
	if err := store.UpdateItem("live", "one", "verified", "Full video decode passed", ""); err == nil {
		t.Fatal("a locked final state write must not be reported as successful")
	}
	if _, err := writer.Exec("ROLLBACK"); err != nil {
		t.Fatal(err)
	}
	const next = "FULL DECODE PROGRESS 14% time=750s speed=5.5x"
	if err := store.UpdateItemProgress("live", "one", next, 750, 5.5); err != nil {
		t.Fatal(err)
	}
	snap, err := store.SnapshotForRun("live")
	if err != nil || len(snap.Items) != 1 || snap.Items[0].Activity != next {
		t.Fatalf("progress did not recover: %+v %v", snap.Items, err)
	}
	if err := store.UpdateItemProgress("live", "absent", next, 750, 5.5); err == nil {
		t.Fatal("a lost claim must still fail")
	}
}

func TestLiveMoveSpeedExpiresAndDoesNotReplaceLastMove(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(Run{ID: "live", QueueName: "qbt-sort", Task: "sort", Status: "running"},
		[]PlanItem{{ID: "one", State: "running", Title: "Moving"}}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateItemProgress("live", "one", "QB MOVE PROGRESS bytes=5242880 elapsed_ms=2000", 0, 0); err != nil {
		t.Fatal(err)
	}
	check := func(want float64) {
		t.Helper()
		snapshot, err := store.Snapshot()
		if err != nil || len(snapshot.Queues) != 1 || snapshot.Queues[0].CurrentMoveMiBPerSecond != want ||
			snapshot.Queues[0].LastMoveMiBPerSecond != 0 || snapshot.Queues[0].CurrentFFmpegSpeedX != 0 {
			t.Fatalf("expected live speed %v; got %+v, %v", want, snapshot.Queues, err)
		}
	}
	check(2.5)
	if _, err := store.db.Exec("UPDATE media_ops_items SET updated_at='2000-01-01T00:00:00Z'"); err != nil {
		t.Fatal(err)
	}
	check(0)
}

func TestQueueWaitAndActiveAge(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	for _, status := range []string{"partial", "running"} {
		if err := store.UpsertPlan(Run{ID: status, Task: "sort", QueueName: "qbt-sort", Status: status},
			[]PlanItem{{ID: "waiting", State: "pending"}, {ID: "review", State: "held"}}); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := store.db.Exec(`UPDATE media_ops_items SET created_at=CASE WHEN run_id='running' AND state='pending' THEN ? ELSE ? END`,
		time.Now().UTC().Add(-time.Minute).Format(timeLayout), time.Now().UTC().Add(-time.Hour).Format(timeLayout)); err != nil {
		t.Fatal(err)
	}
	q := QueueStatus{Name: "qbt-sort"}
	if err := store.populateQueueStats(&q); err != nil || q.WaitingItems != 1 || q.OldestWaitMS < 59000 || q.OldestWaitMS > 70000 || q.LongestActiveMS != 0 {
		t.Fatalf("waiting: %+v %v", q, err)
	}
	if err := store.UpdateItem("running", "waiting", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec(`UPDATE media_ops_items SET active_started_at=? WHERE state='running'`, time.Now().UTC().Add(-3*time.Second).Format(timeLayout)); err != nil {
		t.Fatal(err)
	}
	if err := store.populateQueueStats(&q); err != nil || q.WaitingItems != 0 || q.OldestWaitMS != 0 || q.LongestActiveMS < 2900 || q.LongestActiveMS > 13000 {
		t.Fatalf("active: %+v %v", q, err)
	}
}

func TestQueueStatsWithoutRunningItemsStillReturnsSnapshot(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(Run{ID: "finished-only", Task: "completed-qbt-sort", QueueName: "qbt-sort", Status: "completed"}, []PlanItem{
		{ID: "held", Title: "Held item", State: "held"},
		{ID: "moved", Title: "Last move", State: "moved", SizeBytes: 5 << 20},
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec("UPDATE media_ops_items SET elapsed_ms=2000 WHERE item_id='moved'"); err != nil {
		t.Fatal(err)
	}
	snapshot, err := store.SnapshotForRun("finished-only")
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Queues) != 1 || snapshot.Queues[0].CurrentItems != 0 || snapshot.Queues[0].CurrentItem != "" {
		t.Fatalf("queue stats with no running item = %+v", snapshot.Queues)
	}
	if snapshot.Queues[0].LastMoveMiBPerSecond != 2.5 || snapshot.Queues[0].CurrentMoveMiBPerSecond != 0 {
		t.Fatalf("idle queue must distinguish previous throughput from live speed: %+v", snapshot.Queues)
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

func TestHnimeReplanRequestSurvivesRestartAndQueuesFreshRunAtBoundary(t *testing.T) {
	dbPath := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	run := Run{ID: "hnime-old", Task: "hnime-collection-sort", QueueName: "qbt-sort", Priority: 5, Status: "running", Phase: "applying"}
	items := []PlanItem{
		{ID: "pending", Title: "Not applied", State: "pending"},
		{ID: "failed", Title: "Failure evidence", State: "failed", Error: "preserve this failure"},
	}
	if err := store.UpsertPlan(run, items); err != nil {
		t.Fatal(err)
	}
	requested, err := store.RequestHnimeReplan(run.ID)
	if err != nil || !requested {
		t.Fatalf("RequestHnimeReplan() = %v, %v", requested, err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}

	store, err = Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if resumed, queued, err := store.ResumeInterruptedRun("qbt-sort", run.Task); err != nil || !queued || resumed.ID != run.ID {
		t.Fatalf("ResumeInterruptedRun() = %+v, %v, %v", resumed, queued, err)
	}
	if claimed, ok, err := store.ClaimNextRun("qbt-sort"); err != nil || !ok || claimed.ID != run.ID {
		t.Fatalf("ClaimNextRun() = %+v, %v, %v", claimed, ok, err)
	}
	snapshot, err := store.SnapshotForRun(run.ID)
	if err != nil {
		t.Fatal(err)
	}
	if !snapshot.Run.ReplanRequested {
		t.Fatal("durable replan request was lost on reopen")
	}
	requested, superseded, err := store.CompleteHnimeReplan(run.ID, "hnime-fresh")
	if err != nil || !requested || superseded != 1 {
		t.Fatalf("CompleteHnimeReplan() = %v, %d, %v", requested, superseded, err)
	}
	old, err := store.SnapshotForRun(run.ID)
	if err != nil {
		t.Fatal(err)
	}
	if old.Run.Status != "partial" || old.Run.Superseded != 1 || old.Run.Failed != 1 || old.Run.Pending != 0 || old.Run.ReplanRequested {
		t.Fatalf("old run did not preserve failures and supersede only pending items: %+v", old.Run)
	}
	states := map[string]PlanItem{}
	for _, item := range old.Items {
		states[item.ID] = item
	}
	if states["pending"].State != "superseded" || states["failed"].State != "failed" || states["failed"].Error != "preserve this failure" {
		t.Fatalf("unexpected old run items: %+v", states)
	}
	fresh, err := store.SnapshotForRun("hnime-fresh")
	if err != nil {
		t.Fatal(err)
	}
	if fresh.Run.Status != "queued" || fresh.Run.Task != run.Task || fresh.Run.QueueName != run.QueueName {
		t.Fatalf("fresh run was not atomically queued: %+v", fresh.Run)
	}
}

func TestCompleteHnimeReplanDoesNotCrossRunningItem(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(Run{ID: "hnime-busy", Task: "hnime-collection-sort", QueueName: "qbt-sort", Status: "running"}, []PlanItem{
		{ID: "active", Title: "Active qB move", State: "running"},
		{ID: "pending", Title: "Pending", State: "pending"},
	}); err != nil {
		t.Fatal(err)
	}
	if requested, err := store.RequestHnimeReplan("hnime-busy"); err != nil || !requested {
		t.Fatalf("RequestHnimeReplan() = %v, %v", requested, err)
	}
	if requested, _, err := store.CompleteHnimeReplan("hnime-busy", "hnime-next"); err == nil || requested {
		t.Fatalf("replan crossed a running item: requested=%v err=%v", requested, err)
	}
	snapshot, err := store.SnapshotForRun("hnime-busy")
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.Status != "running" || !snapshot.Run.ReplanRequested || snapshot.Run.Pending != 1 || snapshot.Run.Running != 1 {
		t.Fatalf("running item changed during blocked replan: %+v", snapshot.Run)
	}
}

func TestPlanItemPayloadRoundTripAndCompression(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	payload := bytes.Repeat([]byte("opaque manifest entry\n"), 256)
	if err := store.UpsertPlan(Run{ID: "payload-run", Task: "payload-test", QueueName: "payload-test", Status: "running"}, []PlanItem{
		{ID: "payload-item", Title: "Payload item", State: "pending", Payload: payload},
	}); err != nil {
		t.Fatal(err)
	}

	var compressed []byte
	var checksum string
	if err := store.db.QueryRow(`SELECT payload_zlib, payload_sha256 FROM media_ops_items WHERE run_id=? AND item_id=?`, "payload-run", "payload-item").Scan(&compressed, &checksum); err != nil {
		t.Fatal(err)
	}
	if len(compressed) == 0 || len(compressed) >= len(payload) {
		t.Fatalf("compressed payload size = %d, original size = %d", len(compressed), len(payload))
	}
	digest := sha256.Sum256(payload)
	if checksum != hex.EncodeToString(digest[:]) {
		t.Fatalf("payload checksum = %q, want %q", checksum, hex.EncodeToString(digest[:]))
	}

	snapshot, err := store.SnapshotForRun("payload-run")
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Items) != 1 {
		t.Fatalf("snapshot item count = %d, want 1", len(snapshot.Items))
	}
	if !bytes.Equal(snapshot.Items[0].Payload, payload) {
		t.Fatalf("snapshot payload bytes = %d, want %d", len(snapshot.Items[0].Payload), len(payload))
	}

	pending, err := store.PendingItems("payload-run")
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 1 {
		t.Fatalf("pending item count = %d, want 1", len(pending))
	}
	if !bytes.Equal(pending[0].Payload, payload) {
		t.Fatalf("pending payload bytes = %d, want %d", len(pending[0].Payload), len(payload))
	}
}

func TestPlanItemEmptyPayloadUpsertPreservesExistingPayload(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	want := []byte(`{"torrent":"exact-hash","files":["episode.mkv"]}`)
	run := Run{ID: "payload-preserve-run", Task: "payload-test", QueueName: "payload-test", Status: "running"}
	item := PlanItem{ID: "payload-item", Title: "Payload item", State: "pending", Payload: want}
	if err := store.UpsertPlan(run, []PlanItem{item}); err != nil {
		t.Fatal(err)
	}
	item.Payload = nil
	item.Title = "Updated title"
	if err := store.UpsertPlan(run, []PlanItem{item}); err != nil {
		t.Fatal(err)
	}

	snapshot, err := store.SnapshotForRun(run.ID)
	if err != nil {
		t.Fatal(err)
	}
	if len(snapshot.Items) != 1 {
		t.Fatalf("snapshot item count = %d, want 1", len(snapshot.Items))
	}
	if snapshot.Items[0].Title != item.Title || !bytes.Equal(snapshot.Items[0].Payload, want) {
		t.Fatalf("empty-payload upsert did not preserve existing payload: %+v", snapshot.Items)
	}
}

func TestPlanItemPayloadChecksumFailureIsReported(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	if err := store.UpsertPlan(Run{ID: "payload-corrupt-run", Task: "payload-test", Status: "running"}, []PlanItem{
		{ID: "payload-item", Title: "Payload item", State: "pending", Payload: []byte("original payload")},
	}); err != nil {
		t.Fatal(err)
	}
	wrongDigest := sha256.Sum256([]byte("different payload"))
	if _, err := store.db.Exec(`UPDATE media_ops_items SET payload_sha256=? WHERE run_id=? AND item_id=?`, hex.EncodeToString(wrongDigest[:]), "payload-corrupt-run", "payload-item"); err != nil {
		t.Fatal(err)
	}

	if _, err := store.SnapshotForRun("payload-corrupt-run"); err == nil {
		t.Fatal("SnapshotForRun accepted a payload with a mismatched checksum")
	}
	if _, err := store.PendingItems("payload-corrupt-run"); err == nil {
		t.Fatal("PendingItems accepted a payload with a mismatched checksum")
	}
}

func TestOpenMigratesLegacyPlanItemPayloadColumns(t *testing.T) {
	path := filepath.Join(t.TempDir(), "legacy.sqlite")
	db, err := sql.Open("sqlite", path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.Exec(`CREATE TABLE media_ops_items (
		run_id TEXT NOT NULL,
		item_id TEXT NOT NULL,
		title TEXT NOT NULL,
		state TEXT NOT NULL,
		source_path TEXT NOT NULL DEFAULT '',
		destination_path TEXT NOT NULL DEFAULT '',
		category TEXT NOT NULL DEFAULT '',
		size_bytes INTEGER NOT NULL DEFAULT 0,
		reason TEXT NOT NULL DEFAULT '',
		error TEXT NOT NULL DEFAULT '',
		created_at TEXT NOT NULL,
		updated_at TEXT NOT NULL,
		PRIMARY KEY (run_id, item_id)
	)`)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec(`INSERT INTO media_ops_items(run_id, item_id, title, state, created_at, updated_at) VALUES('legacy-run', 'legacy-item', 'Legacy item', 'pending', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')`); err != nil {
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

	var compressed []byte
	var checksum string
	if err := store.db.QueryRow(`SELECT payload_zlib, payload_sha256 FROM media_ops_items WHERE run_id=? AND item_id=?`, "legacy-run", "legacy-item").Scan(&compressed, &checksum); err != nil {
		t.Fatal(err)
	}
	if len(compressed) != 0 || checksum != "" {
		t.Fatalf("legacy row payload after migration = (%d bytes, %q), want empty", len(compressed), checksum)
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

func TestMaintenanceDoesNotRecoverLiveRun(t *testing.T) {
	path := filepath.Join(t.TempDir(), "progress.sqlite")
	owner, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close()
	run := Run{ID: "live", Task: "full-video-decode", QueueName: "integrity-check", Status: "running", Phase: "full-decode"}
	if err := owner.UpsertPlan(run, []PlanItem{{ID: "one", State: "running"}}); err != nil {
		t.Fatal(err)
	}
	maintenance, err := AttachWorker(path)
	if err != nil {
		t.Fatal(err)
	}
	defer maintenance.Close()
	if err := maintenance.RelocateFollowUps("/incoming/Show", "/final/Show"); err != nil {
		t.Fatal(err)
	}
	if err := owner.UpdateItemProgress(run.ID, "one", "FULL DECODE PROGRESS 5%", 60, 2); err != nil {
		t.Fatal(err)
	}
	snap, err := owner.SnapshotForRun(run.ID)
	if err != nil || snap.Run.Status != "running" || snap.Run.Running != 1 || len(snap.Steps) != 1 || snap.Steps[0].Status != "running" {
		t.Fatalf("maintenance disturbed active run: %+v, %v", snap.Run, err)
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
	if err := store.SetQueuePaused("qbt-sort", true); err != nil {
		t.Fatal(err)
	}
	if err := store.SetQueuePaused("index-sync", true); err == nil {
		t.Fatal("index sync must not be pausable")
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
	if len(snapshot.Runs) != 2 || snapshot.Queues[0].Queued != 1 || !snapshot.Queues[0].Paused {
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
	if len(snapshot.FollowUps) != 0 {
		t.Fatal("unindexed merge queued follow-ups")
	}
	if err := store.MarkMovesIndexed(moves); err != nil {
		t.Fatal(err)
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
	if len(snapshot.FollowUps) != 2 {
		t.Fatalf("expected two follow-up lanes: %+v", snapshot.FollowUps)
	}
	for _, job := range snapshot.FollowUps {
		if job.Scopes != 1 || job.State != "pending" || job.Reason == "" {
			t.Fatalf("merge was not coalesced: %+v", job)
		}
	}
	var generation int
	if err := store.db.QueryRow("SELECT MAX(generation) FROM media_ops_followups").Scan(&generation); err != nil || generation != 1 {
		t.Fatalf("replayed sync generation=%d err=%v", generation, err)
	}
}

func TestMergedCoverageReviewRequiresCompleteSuccessor(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	now := time.Now().UTC()
	const src, dst = "/staging/Head Girl S01 [2-2of_w0]", "/final/Head Girl S01 [3Ew0]"
	_, err = s.db.Exec(`INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES
(?,'episode-coverage','review','Unqueued: 1,3; qB: none; stalled 7d: none; verify library aliases and total',?),
(?,'episode-coverage','completed','Local numbering covers known season total 3',?),
(?,'english-subtitles','review','keep',?)`,
		src, now.Add(-time.Minute).Format(timeLayout), dst, now.Add(time.Minute).Format(timeLayout), dst, now.Format(timeLayout))
	if err != nil {
		t.Fatal(err)
	}
	const member = "Head.Girl.S01E02.720p.x.mkv"
	files := map[string]string{"Head Girl S01E01 480p x.mkv": "90:a", member: "100:b", "Head.Girl.S01E03.720p.x.mkv": "110:c"}
	m := SubtitleMerge{Member: member, Bytes: 100, Started: now, Finished: now}
	check := func(token string) (string, error) {
		return s.SupersedeMergedCoverageReview(src, dst, now, files, m, token)
	}
	token, err := check("")
	if err != nil || token == "" {
		t.Fatal(err)
	}
	m.Bytes++
	if _, err := check(""); err == nil {
		t.Fatal("accepted size mismatch")
	}
	m.Bytes--
	delete(files, "Head.Girl.S01E03.720p.x.mkv")
	files["Head.Girl.S02E03.720p.x.mkv"] = "110:c"
	if _, err := check(""); err == nil {
		t.Fatal("accepted cross-season substitution")
	}
	delete(files, "Head.Girl.S02E03.720p.x.mkv")
	files["Head.Girl.S01E03.720p.x.mkv"] = "110:c"
	if _, err := check(token); err != nil {
		t.Fatal(err)
	}
	if _, err := check(token); err == nil {
		t.Fatal("accepted replay")
	}
	var n int
	if err := s.db.QueryRow("SELECT count(*) FROM media_ops_followups WHERE scope=? AND state IN ('completed','review')", dst).Scan(&n); err != nil || n != 2 {
		t.Fatal(n, err)
	}
}

func TestMergedSubtitleReviewRequiresExactMember(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	start := time.Now().UTC()
	const src, dst = "/staging/old", "/final/show"
	_, err = s.db.Exec(`INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES
(?,'english-subtitles','review','Check hardsubs, sidecars or dialogue (1/1): E05.mkv',?),
(?,'english-subtitles','review','Check hardsubs, sidecars or dialogue (1/2): E02.mkv',?)`,
		src, start.Add(-time.Minute).Format(timeLayout), dst, start.Add(time.Minute).Format(timeLayout))
	if err != nil {
		t.Fatal(err)
	}
	files := map[string]string{"E05.mkv": "100:a", "E02.mkv": "200:b"}
	merge := SubtitleMerge{Member: "E05.mkv", Bytes: 100, Destination: "/staging/merged", Started: start, Finished: start}
	check := func(token string) (string, error) {
		return s.SupersedeMergedSubtitleReview(src, dst, start.Add(time.Second), files, merge, token)
	}
	token, err := check("")
	if err != nil || token == "" {
		t.Fatal(token, err)
	}
	merge.Bytes++
	if _, err := check(""); err == nil {
		t.Fatal("accepted changed size")
	}
	merge.Member, merge.Bytes = "E02.mkv", 200
	if _, err := check(""); err == nil {
		t.Fatal("accepted unrelated member")
	}
	merge.Member, merge.Bytes = "E05.mkv", 100
	if _, err := check(token); err != nil {
		t.Fatal(err)
	}
	var state string
	if err := s.db.QueryRow("SELECT state FROM media_ops_followups WHERE scope=?", dst).Scan(&state); err != nil || state != "review" {
		t.Fatal(state, err)
	}
}

func TestSupersedeSubtitleReviewTruncatedSample(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	start := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	before := start.Add(-time.Minute).Format(timeLayout)
	after := start.Add(time.Minute).Format(timeLayout)
	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := s.db.Exec(query, args...); err != nil {
			t.Fatal(err)
		}
	}
	const prefix = "Check hardsubs, sidecars or dialogue (4/5): "
	exec(`INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES
('/old','english-subtitles','review',?,?),('/new','english-subtitles','review',?,?)`,
		prefix+"A.mkv", before, prefix+"A.mkv, B.mkv, C.mkv", after)
	exec(`INSERT INTO media_ops_runs(id,task,status,started_at,updated_at,finished_at)
VALUES ('run','arrival-decode','completed',?,?,?)`, before, before, before)
	files := map[string]string{}
	for _, name := range []string{"A.mkv", "B.mkv", "C.mkv", "D.mkv", "E.mkv"} {
		files[name] = "100:1234:fp"
		exec(`INSERT INTO media_ops_items(run_id,item_id,title,state,source_path,size_bytes,file_modified_at,created_at,updated_at)
VALUES ('run',?,?,'verified',?,100,1234,?,?)`, name, name, "/old/"+name, before, before)
	}
	check := func(token string) (string, error) {
		return s.SupersedeSubtitleReview("/old", "/new", start, start, files, token)
	}
	token, err := check("")
	if err != nil || token == "" {
		t.Fatal(err)
	}
	files["E.mkv"] = "100:1235:fp"
	if _, err := check(""); err == nil {
		t.Fatal("changed unsampled file")
	}
	files["E.mkv"] = "100:1234:fp"
	exec("UPDATE media_ops_items SET state='failed' WHERE title='D.mkv'")
	if _, err := check(token); err == nil {
		t.Fatal("lost verification between preview and apply")
	}
	exec("UPDATE media_ops_items SET state='verified'")
	if _, err := check(token); err != nil {
		t.Fatal(err)
	}
}

func TestSupersedeSubtitleReview(t *testing.T) {
	s, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	const prefix = "Check hardsubs, sidecars or dialogue "
	const src, dst = "/staging/show", "/final/show"
	start := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	_, err = s.db.Exec(`INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at) VALUES
(?,'english-subtitles','review',?,?), (?,'english-subtitles','review',?,?)`,
		src, prefix+"(2/2): A.mkv, C.mkv", start.Add(-time.Minute).Format(timeLayout),
		dst, prefix+"(1/3): B.mkv", start.Add(time.Minute).Format(timeLayout))
	if err != nil {
		t.Fatal(err)
	}
	files := map[string]string{"A.mkv": "a", "B.mkv": "b", "C.mkv": "c"}
	check := func(token string) (string, error) {
		return s.SupersedeSubtitleReview(src, dst, start, start.Add(time.Second), files, token)
	}
	token, err := check("")
	if err != nil || token == "" {
		t.Fatal(token, err)
	}
	if _, err := s.SupersedeSubtitleReview(src, dst, start, start.Add(time.Hour), files, ""); err == nil {
		t.Fatal("destination review predates move completion")
	}
	delete(files, "C.mkv")
	files["D.mkv"] = "d"
	if _, err := check(""); err == nil {
		t.Fatal("missing older member")
	}
	delete(files, "D.mkv")
	files["C.mkv"] = "different"
	if _, err := check(token); err == nil {
		t.Fatal("changed inventory")
	}
	files["C.mkv"] = "c"
	if _, err := check(token); err != nil {
		t.Fatal(err)
	}
	if _, err := check(token); err == nil {
		t.Fatal("replayed retirement")
	}
	for scope, want := range map[string]string{src: "superseded", dst: "review"} {
		var state string
		if err := s.db.QueryRow("SELECT state FROM media_ops_followups WHERE scope=?", scope).Scan(&state); err != nil || state != want {
			t.Fatal(scope, state, err)
		}
	}
}

func TestRelocateFollowUpsPreservesHoldsAndRejectsCollisions(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	const src = "/incoming/半分_100%"
	const dst = "/final/Show"
	for scope, state := range map[string]string{
		src: "review", src + "/extras": "blocked", src + " II": "cancelled", dst: "completed",
	} {
		if _, err := store.db.Exec(`INSERT INTO media_ops_followups(scope,lane,state,reason,updated_at)
VALUES (?,'english-subtitles',?,'unchanged','stamp')`, scope, state); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.CheckFollowUpRelocation(src, dst); err == nil {
		t.Fatal("preview must reject an occupied review lane")
	}
	if err := store.CheckFollowUpRelocation(src, dst+" I"); err != nil {
		t.Fatal(err)
	}
	if err := store.RelocateFollowUps(src, dst); err == nil {
		t.Fatal("expected conflicting destination to prevent relocation")
	}
	if err := store.RelocateFollowUps(src, dst+" I"); err != nil {
		t.Fatal(err)
	}
	for scope, state := range map[string]string{
		dst + " I": "review", dst + " I/extras": "blocked", src + " II": "cancelled", dst: "completed",
	} {
		var got string
		err := store.db.QueryRow(`SELECT state FROM media_ops_followups WHERE scope=? AND reason='unchanged'`, scope).Scan(&got)
		if err != nil || got != state {
			t.Fatalf("%s: got %q, want %q, err=%v", scope, got, state, err)
		}
	}
}

func TestIndexedMoveRetainsBlockedFollowUp(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	const scope = "/library/Example S01"
	if err := store.UpsertPlan(Run{ID: "sort", Task: "qbt-sort", Status: "running"},
		[]PlanItem{{ID: "one", State: "pending"}, {ID: "two", State: "pending"}}); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"one", "two"} {
		if err := store.RecordMoveScoped("sort", id, "/incoming/"+id, scope+"/"+id, scope); err != nil {
			t.Fatal(err)
		}
		moves, err := store.PendingMoves(10)
		if err != nil || len(moves) != 1 {
			t.Fatalf("pending=%v err=%v", moves, err)
		}
		if err := store.MarkMovesIndexed(moves); err != nil {
			t.Fatal(err)
		}
		if id == "one" {
			if _, err := store.db.Exec("UPDATE media_ops_followups SET state='blocked' WHERE lane='episode-coverage'"); err != nil {
				t.Fatal(err)
			}
		}
	}
	var blocked, pending int
	if err := store.db.QueryRow("SELECT SUM(state='blocked' AND generation=1), SUM(state='pending' AND generation=2) FROM media_ops_followups").Scan(&blocked, &pending); err != nil || blocked != 1 || pending != 1 {
		t.Fatalf("blocked=%d pending=%d err=%v", blocked, pending, err)
	}
	job, err := store.NextFollowUp("english-subtitles")
	if err != nil || job.Generation != 2 || job.Scope != scope {
		t.Fatalf("next=%+v err=%v", job, err)
	}
	if held, err := store.NextFollowUp("episode-coverage"); err != nil || held.Scope != "" {
		t.Fatalf("dispatched blocked job %+v: %v", held, err)
	}
	stale := job
	stale.Generation--
	if err := store.FinishFollowUp(stale, "completed", "old result"); err != nil {
		t.Fatal(err)
	}
	if next, err := store.NextFollowUp(job.Lane); err != nil || next != job {
		t.Fatal("stale result replaced newer work")
	}
	if err := store.FinishFollowUp(job, "review", "unknown coverage"); err != nil {
		t.Fatal(err)
	}
	if next, err := store.NextFollowUp(job.Lane); err != nil || next.Scope != "" {
		t.Fatal("repeated reviewed work")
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

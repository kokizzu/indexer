package domain

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"indexer/conf"
	"indexer/mediaops"
	"indexer/model"
)

func TestIntegrityPendingFolderExtras(t *testing.T) {
	const dir = "/disk/_as/Show"
	rows := []model.FileEntry{
		{Path: dir, IsDir: 1},
		{Path: dir + "/Show.mkv", Fingerprint: "abc", Size: 123},
		{Path: dir + "/Extras", IsDir: 1},
		{Path: dir + "/Extras/Show.mkv", Fingerprint: "xyz", Size: 123},
	}
	if err := checkRenamedVideos(dir, dir, rows, rows); err == nil {
		t.Fatal("flat review accepted nested inventory")
	}
	files := directIntegrityEntries(dir, rows)
	if len(files) != 2 || files[1].Path != dir+"/Show.mkv" {
		t.Fatal(files)
	}
	if err := checkRenamedVideos(dir, dir, files, files); err != nil {
		t.Fatal(err)
	}
}

func TestIntegrityPendingFolderHistory(t *testing.T) {
	s, err := mediaops.Open(filepath.Join(t.TempDir(), "ops.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	run := mediaops.Run{ID: "run", Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue}
	chain := []string{"/disk/_ws2sort/Show [2of_w0]", "/disk/_ws2sort/Show [2Ew0]", "/disk/_ws/Show [2Ew0]"}
	file := "/Show S01E01.mkv"
	path := chain[0] + file
	item := mediaops.PlanItem{ID: mediaIntegrityItemID(path, 7, 123), SourcePath: path, SizeBytes: 7, FileModifiedAt: 123, State: "pending"}
	other := item
	other.SourcePath = chain[0] + "/Show S01E02.mkv"
	other.ID = mediaIntegrityItemID(other.SourcePath, 7, 123)
	if _, ok, err := s.EnqueueRunWithItemsUnique(run, []mediaops.PlanItem{item, other}); err != nil || !ok {
		t.Fatal(ok, err)
	}
	err = repairIntegrityPaths(s, run.ID, []string{item.ID, other.ID}, chain, nil, false)
	if err == nil || !strings.Contains(err.Error(), item.ID) || !strings.Contains(err.Error(), other.ID) {
		t.Fatal("expected every mismatched ID in preview", err)
	}
	row := model.FileEntry{Path: chain[2] + file, Size: 7, ModifiedAt: time.UnixMilli(123)}
	if err := repairIntegrityPaths(s, run.ID, []string{item.ID, other.ID}, chain, []model.FileEntry{row}, true); err == nil {
		t.Fatal("partially applied mismatched selection")
	}
	repair := func(apply bool) error {
		return repairIntegrityPaths(s, run.ID, []string{item.ID}, chain, []model.FileEntry{row}, apply)
	}
	if err := repair(false); err != nil {
		t.Fatal(err)
	}
	row.Size++
	if err := repair(true); err == nil {
		t.Fatal("accepted changed file")
	}
	row.Size--
	// A stale second hop must roll back the first, including its alias.
	hop := item
	hop.SourcePath = chain[1] + file
	hop.ID = mediaIntegrityItemID(hop.SourcePath, hop.SizeBytes, hop.FileModifiedAt)
	step := mediaops.IntegrityRename{Before: item, After: hop}
	if err := s.RepairIntegrityRenames(run.ID, []mediaops.IntegrityRename{step, step}); err == nil {
		t.Fatal("accepted a stale second hop")
	}
	if err := repair(true); err != nil {
		t.Fatal(err)
	}
	if err := repair(true); err == nil {
		t.Fatal("accepted stale selection")
	}
	got, err := s.ClaimIntegrityItem(run.ID, item)
	if err != nil || got.SourcePath != row.Path {
		t.Fatal(got, err)
	}
}

func TestIntegrityPendingFolderPromotion(t *testing.T) {
	s, err := mediaops.Open(filepath.Join(t.TempDir(), "ops.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	run := mediaops.Run{ID: "run", Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue}
	src := "/disk/_ws2sort/Home Town Takeover Canada S01 2026 [-3,7-8of_w0]=check"
	stage := "/disk/_ws2sort/Home Town Takeover Canada S01 2026 [8Ew0]"
	final := "/disk/_ws/Home Town Takeover Canada S01 2026 [8Ew0]"
	file := "/Home Town Takeover Canada S01E03.mkv"
	item := mediaops.PlanItem{ID: mediaIntegrityItemID(src+file, 100, 123), SourcePath: src + file,
		SizeBytes: 100, FileModifiedAt: 123, State: "pending"}
	if _, ok, err := s.EnqueueRunWithItemsUnique(run, []mediaops.PlanItem{item}); err != nil || !ok {
		t.Fatal(ok, err)
	}
	move := func(from, to string) {
		t.Helper()
		row := model.FileEntry{Path: to + file, Size: 100, ModifiedAt: time.UnixMilli(123)}
		if err := followIntegrityRename(s, from, to, []model.FileEntry{row}); err != nil {
			t.Fatal(err)
		}
	}
	move(src, stage)
	move(stage, "/other"+final)
	move(stage, final+" another title")
	move(stage, final)
	got, err := s.ClaimIntegrityItem(run.ID, item)
	if err != nil || got.SourcePath != final+file {
		t.Fatalf("worker claimed %q after promotion: %v", got.SourcePath, err)
	}
}

func TestIntegrityPendingFolderRename(t *testing.T) {
	path := filepath.Join(t.TempDir(), "ops.sqlite")
	s, err := mediaops.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	run := mediaops.Run{ID: "run", Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue}
	src := "/tv/Show S01 [2of_w0]"
	dst := "/tv/Show S01 [3of_w0]"
	var items []mediaops.PlanItem
	var rows []model.FileEntry
	for _, name := range []string{"/pending.mkv", "/running.mkv", "/verified.mkv", "/changed.mkv"} {
		items = append(items, mediaops.PlanItem{ID: mediaIntegrityItemID(src+name, 100, 123), State: "pending", SourcePath: src + name, SizeBytes: 100, FileModifiedAt: 123})
		rows = append(rows, model.FileEntry{Path: dst + name, Size: 100, ModifiedAt: time.UnixMilli(123)})
	}
	rows[3].Size++
	collision := "/tv/other/pending.mkv"
	items = append(items, mediaops.PlanItem{ID: mediaIntegrityItemID(collision, 100, 123), State: "pending", SourcePath: collision, SizeBytes: 100, FileModifiedAt: 123})
	if _, ok, err := s.EnqueueRunWithItemsUnique(run, items); !ok || err != nil {
		t.Fatal(ok, err)
	}
	for i, state := range []string{"running", "verified"} {
		if err := s.UpdateItem(run.ID, items[i+1].ID, state, "", ""); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.PrioritizeIntegrity(run.ID, []string{items[0].ID}, true); err != nil {
		t.Fatal(err)
	}
	if err := followIntegrityRename(s, src, dst, rows); err != nil {
		t.Fatal(err)
	}
	worker, err := mediaops.AttachWorker(path)
	if err != nil {
		t.Fatal(err)
	}
	defer worker.Close()
	for i, row := range rows {
		if active, err := worker.ActiveItem(mediaIntegrityItemID(row.Path, 100, 123)); err != nil || active != (i == 0) {
			t.Fatalf("item %d active=%v err=%v", i, active, err)
		}
	}
	ids, err := s.IntegrityPriorities(run.ID)
	if err != nil || len(ids) != 1 || ids[0] != items[0].ID {
		t.Fatal(ids, err)
	}
	row := rows[0]
	row.Path = collision
	if err := followIntegrityRename(s, dst, filepath.Dir(collision), []model.FileEntry{row}); err == nil {
		t.Fatal("accepted occupied destination")
	}
	row.Path = "/tv/Show S01 [4of_w0]/pending.mkv"
	if err := followIntegrityRename(s, dst, filepath.Dir(row.Path), []model.FileEntry{row}); err != nil {
		t.Fatal(err)
	}
	got, err := s.ClaimIntegrityItem(run.ID, items[0])
	if err != nil || got.SourcePath != row.Path {
		t.Fatal(got, err)
	}
	if _, err := s.ClaimIntegrityItem(run.ID, items[0]); err == nil {
		t.Fatal("reclaimed running item")
	}
}

func TestIntegrityPriorityBetweenFiles(t *testing.T) {
	store, err := mediaops.Open(filepath.Join(t.TempDir(), "ops.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	run := mediaops.Run{ID: "volume-run", Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue}
	items := []mediaops.PlanItem{
		{ID: "a", SourcePath: "/one/a", State: "pending", SizeBytes: 1},
		{ID: "b", SourcePath: "/one/b", State: "pending", SizeBytes: 2},
		{ID: "c", SourcePath: "/one/c", State: "pending", SizeBytes: 3},
		{ID: "d", SourcePath: "/two/d", State: "pending", SizeBytes: 1},
	}
	if _, created, err := store.EnqueueRunWithItemsUnique(run, items); err != nil || !created {
		t.Fatalf("enqueue: %v %v", created, err)
	}
	next := integrityPicker(items[:3])
	if next(nil).ID != "a" {
		t.Fatal("ordinary order changed")
	}
	if err := store.UpdateItem(run.ID, "a", "running", "", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := store.PrioritizeIntegrity(run.ID, []string{"b", "a"}, true); err == nil {
		t.Fatal("accepted running item")
	}
	for _, apply := range []bool{false, true, true} {
		if _, err := store.PrioritizeIntegrity(run.ID, []string{"d", "c"}, apply); err != nil {
			t.Fatal(err)
		}
		ids, err := store.IntegrityPriorities(run.ID)
		if err != nil || (!apply && len(ids) != 0) || (apply && len(ids) != 2) {
			t.Fatalf("priority list %v: %v", ids, err)
		}
	}
	ids, err := store.IntegrityPriorities(run.ID)
	if err != nil || next(ids).ID != "c" || next(ids).ID != "b" {
		t.Fatalf("priority must not repeat or cross volumes: %v %v", ids, err)
	}
	if err := store.UpdateItem(run.ID, "c", "held", "edition", ""); err != nil {
		t.Fatal(err)
	}
	ids, err = store.IntegrityPriorities(run.ID)
	if err != nil || len(ids) != 1 || ids[0] != "d" {
		t.Fatalf("held claim still prioritized: %v %v", ids, err)
	}
}

func TestMediaOpsIntegrityOrder(t *testing.T) {
	items := []mediaops.PlanItem{
		{SourcePath: "/disk/_ws/Other/1.mkv", SizeBytes: 1},
		{SourcePath: "/disk/_as-new/Batch/Extras/1.mkv", SizeBytes: 2},
		{SourcePath: "/disk/_ws2sort/Kiff S02/54.mkv", SizeBytes: 90},
		{SourcePath: "/disk/_ws2sort/Kiff S02/27.mkv", SizeBytes: 80},
		{SourcePath: "/disk/_as-new/Batch/2.mkv", SizeBytes: 200},
		{SourcePath: "/disk/_es2sort/Single/1.mkv", SizeBytes: 100},
		{SourcePath: "/disk/_as-new-old/3.mkv", SizeBytes: 3},
	}
	orderIntegrityItems(items)
	for i, want := range []int64{100, 80, 90, 2, 200, 1, 3} {
		if items[i].SizeBytes != want {
			t.Fatalf("position %d: got %s, expected size %d", i, items[i].SourcePath, want)
		}
	}
}

func TestStartMediaOpsIntegrityQueueRechecksCurrentInventory(t *testing.T) {
	root := t.TempDir()
	library := filepath.Join(root, "library")
	if err := os.MkdirAll(library, 0o700); err != nil {
		t.Fatal(err)
	}
	goodPath := filepath.Join(library, "good.mkv")
	badPath := filepath.Join(library, "bad.mkv")
	subtitlePath := filepath.Join(library, "good.srt")
	indexedPaths := []string{goodPath, badPath, subtitlePath}
	for _, path := range indexedPaths {
		if err := os.WriteFile(path, []byte("fixture video bytes for "+filepath.Base(path)), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		entries := make([]map[string]any, 0, len(indexedPaths)+1)
		rootInfo, err := os.Stat(library)
		if err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		entries = append(entries, map[string]any{
			"path": library, "dir": filepath.Dir(library), "base": filepath.Base(library), "ext": "",
			"root": library, "rootKind": "sorted", "is_dir": 1, "size": 0,
			"modifiedAt": rootInfo.ModTime().UnixMilli(),
		})
		for _, path := range indexedPaths {
			info, err := os.Stat(path)
			if err != nil {
				t.Error(err)
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			entries = append(entries, map[string]any{
				"path": path, "dir": library, "base": filepath.Base(path), "ext": ".mkv",
				"root": library, "rootKind": "sorted", "is_dir": 0, "size": info.Size(),
				"modifiedAt": info.ModTime().UnixMilli(),
			})
		}
		for _, entry := range entries {
			if err := json.NewEncoder(w).Encode(entry); err != nil {
				t.Error(err)
				return
			}
		}
	}))
	defer clickhouse.Close()

	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	makefile := "media-ops-integrity-check:\n" +
		"\t@case \"$$MEDIA_AUDIT_FILE\" in *bad.mkv) printf '%s\\n' 'fixture decode failure'; exit 1;; *) printf 'FULL DECODE PROGRESS 100%% time=60s speed=1x %s\\n' \"$$MEDIA_AUDIT_FILE\"; printf 'FULL DECODE PASS %s\\n' \"$$MEDIA_AUDIT_FILE\";; esac\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{
		MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root,
		ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer", SortedRoots: []string{library}, MoviesExts: []string{"mkv"},
	})
	d.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())

	first, err := d.StartMediaOpsIntegrityCheck()
	if err != nil {
		t.Fatal(err)
	}
	if first.Run.QueueName != mediaOpsIntegrityQueue || first.Run.Task != mediaOpsIntegrityTask || first.Run.Total != 2 {
		t.Fatalf("integrity queue included nonvideo files or has unexpected task state: %+v items=%+v", first.Run, first.Items)
	}

	first = waitMediaOpsRun(t, d, first.Run.ID)
	if first.Run.Status != "partial" || first.Run.Verified != 1 || first.Run.Failed != 1 || first.Run.Pending != 0 {
		t.Fatalf("first integrity run = %+v", first.Run)
	}
	states := map[string]string{}
	for _, item := range first.Items {
		states[item.SourcePath] = item.State
	}
	if states[goodPath] != "verified" || states[badPath] != "failed" {
		t.Fatalf("integrity item states = %#v", states)
	}

	second, err := d.StartMediaOpsIntegrityCheck()
	if err != nil {
		t.Fatal(err)
	}
	if second.Run.ID == first.Run.ID || second.Run.Total != 2 {
		t.Fatalf("new integrity run should recheck the current inventory: first=%+v second=%+v", first.Run, second.Run)
	}
	secondPaths := map[string]bool{}
	for _, item := range second.Items {
		secondPaths[item.SourcePath] = true
	}
	if len(secondPaths) != 2 || !secondPaths[goodPath] || !secondPaths[badPath] {
		t.Fatalf("new integrity run items = %+v, want both current videos", second.Items)
	}
	second = waitMediaOpsRun(t, d, second.Run.ID)
	if second.Run.Status != "partial" || second.Run.Verified != 1 || second.Run.Failed != 1 || second.Run.Pending != 0 {
		t.Fatalf("retry run did not finish independently: %+v items=%+v", second.Run, second.Items)
	}
}

func TestMediaOpsIntegrityStartProgressFailureFinishesRun(t *testing.T) {
	root := t.TempDir()
	dbPath := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := mediaops.Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	item := mediaops.PlanItem{ID: "video", Title: "video.mkv", State: "pending", SourcePath: "/library/video.mkv", SizeBytes: 10}
	run, _, err := store.EnqueueRunWithItemsUnique(mediaops.Run{
		ID: "integrity-start-failure", Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue,
	}, []mediaops.PlanItem{item})
	if err != nil {
		t.Fatal(err)
	}
	if _, claimed, err := store.ClaimNextRun(mediaOpsIntegrityQueue); err != nil || !claimed {
		t.Fatalf("claim run: claimed=%t err=%v", claimed, err)
	}
	db, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	_, err = db.Exec(`CREATE TRIGGER fail_integrity_start BEFORE UPDATE ON media_ops_runs
WHEN OLD.id='integrity-start-failure' AND NEW.status='running' AND NEW.phase='full-decode'
BEGIN SELECT RAISE(FAIL, 'injected start progress failure'); END`)
	if err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsWorkflowDir: root})
	d.runMediaOpsIntegrity(context.Background(), mediaops.Workflow{Dir: root}, store, run.ID)
	snapshot, err := store.SnapshotForRun(run.ID)
	if err != nil {
		t.Fatal(err)
	}
	if snapshot.Run.Status != "failed" || !strings.Contains(snapshot.Run.LastError, "injected start progress failure") {
		t.Fatalf("start-progress failure left run wedged: %+v", snapshot.Run)
	}
}

func TestStartMediaOpsHnimeSortPersistsHeldPlanWithoutApplying(t *testing.T) {
	root := t.TempDir()
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	plan, err := json.Marshal(map[string]any{"items": []any{map[string]any{
		"id": "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789", "title": "Held collection item",
		"state": "held", "reason": "active manifest overlap", "sourcePath": "/media/kyz/sshhlashtor/_hnime/Held",
		"destinationPath":  "/media/kyz/sshflashtor/_hnime/Held [1Ew0]",
		"destinationScope": "/media/kyz/sshflashtor/_hnime", "category": "Hnime", "sizeBytes": 123,
		"payload": map[string]any{"qbt_hash": "0123456789abcdef0123456789abcdef01234567"},
	}}})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "media-sort-hnime-plan:\n\t@printf '%s\\n' '" + string(plan) + "'\n" +
		"media-sort-hnime-apply-item:\n\t@printf '%s\\n' 'unexpected apply' >&2; exit 9\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	started, err := d.StartMediaOpsHnimeSort()
	if err != nil {
		t.Fatal(err)
	}
	if started.Run.QueueName != mediaOpsSortQueue || started.Run.Task != mediaOpsHnimeTask {
		t.Fatalf("unexpected queued Hnime run: %+v", started.Run)
	}
	finished := waitMediaOpsRun(t, d, started.Run.ID)
	if finished.Run.Status != "partial" || finished.Run.Total != 1 || finished.Run.Held != 1 || finished.Run.Pending != 0 {
		t.Fatalf("unexpected held-only Hnime result: %+v", finished.Run)
	}
	if finished.Items[0].ID != "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789" || finished.Items[0].Reason != "active manifest overlap" {
		t.Fatalf("held Hnime item was not preserved: %+v", finished.Items)
	}
}

func TestStartMediaOpsHnimeSortReplansAtSafeItemBoundary(t *testing.T) {
	root := t.TempDir()
	sorterDir := filepath.Join(root, "scripts", "media-sort")
	if err := os.MkdirAll(sorterDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sorterDir, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	planMarker := filepath.Join(root, "first-plan-done")
	applyMarker := filepath.Join(root, "first-apply-started")
	releaseMarker := filepath.Join(root, "release-first-apply")
	applyCount := filepath.Join(root, "apply-count")
	canonical := "/media/kyz/sshflashtor/_hnime"
	firstHash := strings.Repeat("1", 40)
	staleHash := strings.Repeat("2", 40)
	freshHash := strings.Repeat("3", 40)

	planItem := func(hash, id, title, file string) map[string]any {
		return map[string]any{
			"id": id, "title": title, "state": "pending", "reason": "fixture plan",
			"sourcePath":       canonical + "/" + file,
			"destinationPath":  canonical + "/Harem Camp [8Ew0]/" + file,
			"destinationScope": canonical, "category": "Hnime", "sizeBytes": 10,
			"payload": map[string]any{"qbt_hash": hash, "detach_after_move": false},
		}
	}
	firstPlan, err := json.Marshal(map[string]any{"items": []any{
		planItem(firstHash, strings.Repeat("a", 64), "First item", "first.mkv"),
		planItem(staleHash, strings.Repeat("b", 64), "Stale second item", "stale.mkv"),
	}})
	if err != nil {
		t.Fatal(err)
	}
	freshPlan, err := json.Marshal(map[string]any{"items": []any{
		planItem(freshHash, strings.Repeat("c", 64), "Fresh item", "fresh.mkv"),
	}})
	if err != nil {
		t.Fatal(err)
	}
	firstReceipt, err := json.Marshal(mediaops.HnimeApplyResult{
		Hash: firstHash, SourcePath: canonical + "/first.mkv", DestinationScope: canonical,
		Detail: "first fixture item verified",
	})
	if err != nil {
		t.Fatal(err)
	}
	freshReceipt, err := json.Marshal(mediaops.HnimeApplyResult{
		Hash: freshHash, SourcePath: canonical + "/fresh.mkv", DestinationScope: canonical,
		Detail: "fresh fixture item verified",
	})
	if err != nil {
		t.Fatal(err)
	}
	makefile := "media-sort-hnime-plan:\n" +
		"\t@if test -e '" + planMarker + "'; then printf '%s\\n' '" + string(freshPlan) + "'; else printf '%s\\n' '" + string(firstPlan) + "'; touch '" + planMarker + "'; fi\n" +
		"media-sort-hnime-apply-item:\n" +
		"\t@count=$$(wc -c < '" + applyCount + "' 2>/dev/null || printf 0); printf x >> '" + applyCount + "'; " +
		"if test $$count -eq 0; then touch '" + applyMarker + "'; while test ! -e '" + releaseMarker + "'; do sleep 0.01; done; printf '%s\\n' '" + string(firstReceipt) + "'; " +
		"elif test $$count -eq 1; then printf '%s\\n' '" + string(freshReceipt) + "'; else exit 8; fi\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	started, err := d.StartMediaOpsHnimeSort()
	if err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(applyMarker); err == nil {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if _, err := os.Stat(applyMarker); err != nil {
		t.Fatalf("first Hnime apply did not start: %v", err)
	}
	requested, err := d.RequestMediaOpsHnimeReplan(started.Run.ID)
	if err != nil || !requested.Run.ReplanRequested {
		t.Fatalf("replan request = %+v, %v", requested.Run, err)
	}
	if err := os.WriteFile(releaseMarker, nil, 0o600); err != nil {
		t.Fatal(err)
	}

	old := waitMediaOpsRun(t, d, started.Run.ID)
	if old.Run.Status != "partial" || old.Run.Verified != 1 || old.Run.Superseded != 1 || old.Run.Pending != 0 || old.Run.Failed != 0 || old.Run.ReplanRequested {
		t.Fatalf("old run did not finish at the safe boundary: %+v items=%+v", old.Run, old.Items)
	}
	oldStates := map[string]string{}
	for _, item := range old.Items {
		oldStates[item.ID] = item.State
	}
	if oldStates[strings.Repeat("a", 64)] != "verified" || oldStates[strings.Repeat("b", 64)] != "superseded" {
		t.Fatalf("old item states = %#v, want verified first item and superseded stale item", oldStates)
	}

	var freshRun mediaops.Run
	for _, run := range old.Runs {
		if run.ID != started.Run.ID && run.Task == mediaOpsHnimeTask {
			freshRun = run
			break
		}
	}
	if freshRun.ID == "" {
		t.Fatalf("fresh Hnime run missing after replan: %+v", old.Runs)
	}
	fresh := waitMediaOpsRun(t, d, freshRun.ID)
	if fresh.Run.Status != "completed" || fresh.Run.Verified != 1 || fresh.Run.Failed != 0 || len(fresh.Items) != 1 || fresh.Items[0].ID != strings.Repeat("c", 64) {
		t.Fatalf("fresh plan did not run independently: %+v items=%+v", fresh.Run, fresh.Items)
	}
	count, err := os.ReadFile(applyCount)
	if err != nil || len(count) != 2 {
		t.Fatalf("apply count = %d bytes, err=%v; want exactly active+fresh items", len(count), err)
	}
}

func waitMediaOpsRun(t *testing.T, d *Domain, runID string) mediaops.Snapshot {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		store, err := d.mediaOpsStore()
		if err != nil {
			t.Fatal(err)
		}
		snapshot, err := store.SnapshotForRun(runID)
		if err != nil {
			t.Fatal(err)
		}
		if snapshot.Run.Status != "running" && snapshot.Run.Status != "queued" {
			return snapshot
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("media ops run did not finish within the test deadline")
	return mediaops.Snapshot{}
}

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

func TestGuardPlanItemsKeepsBatchMergeCleanupOutOfSingleEpisodeGuard(t *testing.T) {
	items := []mediaops.PlanItem{
		{
			ID: "batch", State: "pending",
			Action:       "merge_qbt_batch",
			SourcePath:   "/library/_as-new/Atashinchi NEXT S01E01.mkv",
			CleanupPaths: []string{"/library/_as/Atashinchi NEXT S01E02.mkv", "/library/_as/Atashinchi NEXT S01E04.mkv"},
			Reason:       "merge complete season batch",
		},
		{
			ID: "single", State: "pending",
			SourcePath:   "/library/_as-new/Example S01E01.mkv",
			CleanupPaths: []string{"/library/_as/Example S01E02.mkv"},
			Reason:       "move: single-file cleanup",
		},
	}

	guardPlanItems(items)
	if items[0].State != "pending" || strings.Contains(items[0].Reason, "safety hold") {
		t.Fatalf("multi-episode batch was incorrectly held: %+v", items[0])
	}
	if items[1].State != "held" || !strings.Contains(items[1].Reason, "cleanup candidate episode identity") {
		t.Fatalf("single-file conflict lost its safety hold: %+v", items[1])
	}
}

func TestMediaOpsRetainedFileDetach(t *testing.T) {
	for _, verify := range []string{"verify PASS Example", "verify FAIL Example", "verify PASS Other", "nothing selected"} {
		t.Run(verify, func(t *testing.T) {
			root := t.TempDir()
			scripts := filepath.Join(root, "scripts", "media-sort")
			if err := os.MkdirAll(scripts, 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(scripts, "sort_finished_qbt_current.py"), nil, 0o600); err != nil {
				t.Fatal(err)
			}
			dir := filepath.Join(root, "state", "media-sort", "sorter")
			if err := os.MkdirAll(dir, 0o700); err != nil {
				t.Fatal(err)
			}
			makefile := "apply-sort-finished-qbt-current-selected:\n" +
				"\t@printf 'hash\\tresult\\tdetail\\n%s\\tremoved_qbt_record_retained_file\\tretained\\n' \"$$QBT_SORT_HASHES\" > '" + filepath.Join(dir, "sort_finished_qbt_current_results.tsv") + "'\n" +
				"verify-sort-finished-qbt-current-selected:\n\t@echo '" + verify + "'\n"
			if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
				t.Fatal(err)
			}
			store, err := mediaops.Open(filepath.Join(root, "progress.sqlite"))
			if err != nil {
				t.Fatal(err)
			}
			defer store.Close()
			const scope = "/library/_as/Example S01"
			item := mediaops.PlanItem{ID: strings.Repeat("a", 40), State: "pending", Title: "Example", SourcePath: scope + "/01.mkv"}
			if err := store.UpsertPlan(mediaops.Run{ID: "sort", Task: "qbt-sort", Status: "running"}, []mediaops.PlanItem{item}); err != nil {
				t.Fatal(err)
			}
			// Keep both workers occupied so the queued receipts can be inspected.
			d := New(conf.Config{})
			d.mediaOpsWorkers["episode-coverage"] = true
			d.mediaOpsWorkers["english-subtitles"] = true
			got, changed, retry, detail := d.applyMediaOpsSortItem(context.Background(), mediaops.Workflow{Dir: root}, store, "sort", item, func(string, []mediaops.PlanItem, string) {})
			wantState, wantScope := "failed", ""
			if verify == "verify PASS Example" {
				wantState, wantScope = "verified", scope
			}
			if got.State != wantState || !changed || retry || (detail == "") != (wantState == "verified") {
				t.Fatalf("state=%s changed=%v retry=%v detail=%s", got.State, changed, retry, detail)
			}
			if snap, err := store.Snapshot(); err != nil || len(snap.Items) != 1 || snap.Items[0].State != wantState {
				t.Fatalf("persisted state: %+v, %v", snap.Items, err)
			}
			if n, err := store.PendingSyncCount(); err != nil || n != 0 {
				t.Fatalf("unexpected path changes: %d, %v", n, err)
			}
			for _, lane := range []string{"episode-coverage", "english-subtitles"} {
				if job, err := store.NextFollowUp(lane); err != nil || job.Scope != wantScope {
					t.Fatalf("%s job=%+v err=%v", lane, job, err)
				}
			}
		})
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
	makefile := planGroupMakeTarget(t, map[string]string{
		"action": "move", "status": "apply", "hash": hash, "qbt_name": "Example S01E01",
		"source": "/incoming/e01.mkv", "source_size": "123", "destination_dir": "/media/_as/Example S01",
		"destination": "/media/_as/Example S01/e01.mkv", "reason": "verified", "cleanup_extras": "[]",
	}) +
		"apply-sort-finished-qbt-current:\n\t@false\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@printf 'FULL DECODE PROGRESS 50%% time=5s speed=2.0x /incoming/e01.mkv\\n'\n" +
		"\t@sleep 0.2\n" +
		"\t@printf 'QB MOVE PROGRESS bytes=5242880 elapsed_ms=2000\\n'\n" +
		"\t@sleep 0.2\n" +
		"\t@printf 'hash\\tresult\\tdetail\\n%s\\tmoved_and_qbt_removed\\tqB move verified\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'\n" +
		"\t@printf '[1/1] qB move /incoming/e01.mkv -> /media/_as/Example S01\\n'\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS /incoming/e01.mkv Example S01E01\\n'\n"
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
	seenProgress, seenMove := false, false
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		snapshot, err := d.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(snapshot.Run.Activity, "FULL DECODE PROGRESS 50%") && snapshot.Run.CurrentItem == "Example S01E01" {
			seenProgress = true
		}
		for _, queue := range snapshot.Queues {
			if queue.CurrentMoveMiBPerSecond == 2.5 && queue.CurrentFFmpegSpeedX == 0 {
				seenMove = true
			}
		}
		if snapshot.Run.Status != "running" {
			if snapshot.Run.Status != "completed" || snapshot.Run.Moved != 1 || snapshot.Run.Failed != 0 || snapshot.PendingSync != 1 || !seenProgress || !seenMove {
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
	makefile := planGroupMakeTarget(t, map[string]string{
		"action": "delete_qbt_duplicate", "status": "apply", "hash": hash, "qbt_name": "Example S01E12",
		"source": "/incoming/duplicate.mkv", "destination_dir": "/library/Example S01",
		"destination": "/library/Example S01/E12.mkv", "reason": "merge aliases", "merge_count": "2",
		"merge_plan":    "move=>/library/Old/E01.mkv=>/library/Example S01/E01.mkv|delete=>/library/Old/E02.mkv=>/library/Example S01/E02.mkv",
		"merge_sources": "/library/Old",
	}) +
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

func TestMediaOpsPostMoveLanes(t *testing.T) {
	root, err := filepath.Abs("..")
	if err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{MediaOpsWorkflowDir: root})
	store, err := mediaops.Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(mediaops.Run{ID: "sort", Task: "qbt-sort", Status: "running"},
		[]mediaops.PlanItem{{ID: "one", State: "pending"}, {ID: "two", State: "pending"}}); err != nil {
		t.Fatal(err)
	}
	for id, scope := range map[string]string{"one": t.TempDir() + "/It's $5 & more [2Ew0]", "two": "/unmarked"} {
		if err := store.RecordMoveScoped("sort", id, "/incoming/"+id, scope+"/"+id, scope); err != nil {
			t.Fatal(err)
		}
	}
	moves, err := store.PendingMoves(10)
	if err != nil || len(moves) != 2 {
		t.Fatalf("pending=%v err=%v", moves, err)
	}
	if err := store.MarkMovesIndexed(moves); err != nil {
		t.Fatal(err)
	}
	d.startMediaFollowUps(store)
	d.startMediaFollowUps(store)
	for deadline := time.Now().Add(5 * time.Second); ; {
		d.mediaOpsWorkerMu.Lock()
		idle := len(d.mediaOpsWorkers) == 0
		d.mediaOpsWorkerMu.Unlock()
		if idle {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("follow-ups still running")
		}
		time.Sleep(10 * time.Millisecond)
	}
	snapshot, err := store.Snapshot()
	if err != nil || len(snapshot.FollowUps) != 4 {
		t.Fatalf("follow-ups: %+v %v", snapshot.FollowUps, err)
	}
	for _, result := range snapshot.FollowUps {
		if result.Scope == "" {
			t.Fatal("missing review path")
		}
		if !(result.State == "deferred" && strings.Contains(result.Reason, "mount") ||
			result.State == "review" && strings.Contains(result.Reason, "marked title")) {
			t.Fatalf("unexpected follow-up: %+v", result)
		}
	}
}

func TestMediaOpsPauseBoundary(t *testing.T) {
	store, err := mediaops.Open(filepath.Join(t.TempDir(), "state.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.SetQueuePaused(mediaOpsIntegrityQueue, true); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	if err := waitMediaOpsResume(ctx, store, mediaOpsSortQueue); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- waitMediaOpsResume(ctx, store, mediaOpsIntegrityQueue) }()
	select {
	case err := <-done:
		t.Fatalf("paused queue admitted the next file: %v", err)
	case <-time.After(50 * time.Millisecond):
	}
	if err := store.SetQueuePaused(mediaOpsIntegrityQueue, false); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

func TestStartMediaOpsSortRefreshesSiblingsBeforeNextApply(t *testing.T) {
	checkSiblingRefresh(t, false)
}

func TestStartMediaOpsSortRefreshesPlaybackHoldAfterDelete(t *testing.T) {
	checkSiblingRefresh(t, true)
}

func checkSiblingRefresh(t *testing.T, deleteFirst bool) {
	root := t.TempDir()
	for _, dir := range []string{"state/media-sort/sorter", "scripts/media-sort"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "scripts/media-sort/sort_finished_qbt_current.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	first, sibling, other := strings.Repeat("a", 40), strings.Repeat("b", 40), strings.Repeat("c", 40)
	row := func(hash, title, folder string) map[string]string {
		return map[string]string{"action": "move", "status": "apply", "hash": hash, "qbt_name": title,
			"source": "/incoming/" + title + ".mkv", "source_size": "123", "destination_dir": folder,
			"destination": folder + "/" + title + ".mkv"}
	}
	primary := row(first, "Example S01E01", "/media/_as/Old")
	next := row(sibling, "Example S01E02", "/media/_as/Old")
	if deleteFirst {
		primary["action"] = "delete_qbt_duplicate"
		next["action"], next["status"] = "review", "review"
		next["reason"] = "duplicate awaiting cached playback evidence; retain both copies"
	}
	initial := planGroupCommand(t, primary, next)
	independent := planGroupCommand(t, row(other, "Another S01E03", "/media/_as/Another"))
	held := row(strings.Repeat("d", 40), "Waiting S01E01", "/media/_as/Waiting")
	held["status"] = "review"
	review := planGroupCommand(t, held)
	refresh := planGroupCommand(t, row(sibling, "Example S01E02", "/media/_as/New"))
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@case \"$$QBT_SORT_ATTEMPTED\" in *" + held["hash"] + "*) ;; *) " + review + ";; esac\n" +
		"\t@if test ! -f applied; then " + initial + "; " + independent + "; else echo \"$$QBT_SORT_ATTEMPTED\" >> skips; " + refresh + "; fi\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@echo \"$$QBT_SORT_HASHES\" >> applied\n" +
		"\t@result=moved_and_qbt_removed; if test \"" + primary["action"] + "\" = delete_qbt_duplicate && test \"$$QBT_SORT_HASHES\" = " + first + "; then result=deleted_qbt_and_file; fi; " +
		"printf 'hash\\tresult\\tdetail\\n%s\\t%s\\tverified\\n' \"$$QBT_SORT_HASHES\" \"$$result\" > state/media-sort/sorter/sort_finished_qbt_current_results.tsv\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}
	d := New(conf.Config{MediaOpsDB: filepath.Join(root, "progress.sqlite"), MediaOpsWorkflowDir: root})
	started, err := d.StartMediaOpsSort()
	if err != nil {
		t.Fatal(err)
	}
	snapshot := waitMediaOpsRun(t, d, started.Run.ID)
	order, err := os.ReadFile(filepath.Join(root, "applied"))
	wantDeleted := 0
	if deleteFirst {
		wantDeleted = 1
	}
	if err != nil || string(order) != first+"\n"+other+"\n"+sibling+"\n" || snapshot.Run.Moved != 3-wantDeleted || snapshot.Run.Deleted != wantDeleted {
		t.Fatalf("apply order %q: %v, run %+v", order, err, snapshot.Run)
	}
	skips, err := os.ReadFile(filepath.Join(root, "skips"))
	secondPass, _, _ := strings.Cut(string(skips), "\n")
	passes := strings.Split(strings.TrimSpace(string(skips)), "\n")
	if !strings.Contains(secondPass, held["hash"]) || strings.Contains(passes[len(passes)-1], held["hash"]) || snapshot.Run.Held != 1 {
		t.Fatalf("defer held title until fresh drain pass: exclusions=%q held=%d", skips, snapshot.Run.Held)
	}
	if err != nil || !strings.Contains(secondPass, first) || !strings.Contains(secondPass, other) || strings.Contains(secondPass, sibling) {
		t.Fatalf("unexpected second-pass exclusions %q: %v", skips, err)
	}
	for _, item := range snapshot.Items {
		if item.ID == sibling && item.DestinationPath != "/media/_as/New/Example S01E02.mkv" {
			t.Fatalf("stale sibling: %+v", item)
		}
	}
}

func TestStartMediaOpsSortRefreshesAStaleTitlePlanAfterApplyGuard(t *testing.T) {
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
	firstEvent := planGroupCommand(t, map[string]string{
		"action": "move", "status": "apply", "hash": hash, "qbt_name": "Example S01E01",
		"source": "/incoming/e01.mkv", "source_size": "123", "destination_dir": "/media/_as/Old Example",
		"destination": "/media/_as/Old Example/e01.mkv", "reason": "initial title route",
	})
	refreshedEvent := planGroupCommand(t, map[string]string{
		"action": "move", "status": "apply", "hash": hash, "qbt_name": "Example S01E01",
		"source": "/incoming/e01.mkv", "source_size": "123", "destination_dir": "/media/_as/Example S01",
		"destination": "/media/_as/Example S01/e01.mkv", "reason": "refreshed title route",
	})
	planMarker := filepath.Join(root, "first-plan")
	refreshMarker := filepath.Join(root, "refreshed-plan")
	applyMarker := filepath.Join(root, "first-apply")
	resultsPath := filepath.Join(root, "state", "media-sort", "sorter", "sort_finished_qbt_current_results.tsv")
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@if test -e '" + refreshMarker + "'; then :; elif test -e '" + planMarker + "'; then " + refreshedEvent + "; touch '" + refreshMarker + "'; else " + firstEvent + "; touch '" + planMarker + "'; fi\n" +
		"apply-sort-finished-qbt-current-selected:\n" +
		"\t@if test -e '" + applyMarker + "'; then printf 'hash\\tresult\\tdetail\\n%s\\tmoved_and_qbt_removed\\tverified refreshed move\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'; else printf 'hash\\tresult\\tdetail\\n%s\\terror\\tdestination is occupied\\n' \"$$QBT_SORT_HASHES\" > '" + resultsPath + "'; touch '" + applyMarker + "'; exit 1; fi\n" +
		"verify-sort-finished-qbt-current-selected:\n\t@printf 'verify PASS Example S01E01\\n'\n"
	if err := os.WriteFile(filepath.Join(root, "Makefile"), []byte(makefile), 0o600); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MediaOpsWorkflowDir: root})
	started, err := d.StartMediaOpsSort()
	if err != nil {
		t.Fatal(err)
	}
	snapshot := waitMediaOpsRun(t, d, started.Run.ID)
	if snapshot.Run.Status != "completed" || snapshot.Run.Moved != 1 || snapshot.Run.Failed != 0 {
		t.Fatalf("stale plan was not refreshed after apply guard: %+v", snapshot.Run)
	}
	if len(snapshot.Items) != 1 || snapshot.Items[0].State != "moved" || snapshot.Items[0].DestinationPath != "/media/_as/Example S01/e01.mkv" {
		t.Fatalf("unexpected refreshed item result: %+v", snapshot.Items)
	}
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
	markerPath := filepath.Join(planDir, "first_plan_done")
	resultsPath := filepath.Join(planDir, "sort_finished_qbt_current_results.tsv")
	planEvent := planGroupCommand(t, map[string]string{
		"action": "move", "status": "apply", "hash": hash, "qbt_name": "Example S01E01",
		"source": "/incoming/e01.mkv", "source_size": "123", "destination_dir": "/media/_as/Example S01",
		"destination": "/media/_as/Example S01/e01.mkv", "reason": "verified", "cleanup_extras": "[]",
	})
	makefile := "plan-sort-finished-qbt-current-stream:\n" +
		"\t@if test -e '" + markerPath + "'; then :; else " + planEvent + "; touch '" + markerPath + "'; fi\n" +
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
	makefile := planGroupMakeTarget(t, map[string]string{
		"action": "move_remove_qbt", "status": "apply", "hash": hash, "qbt_name": "Final Table S01E05",
		"source": "/incoming/Final.Table.S01E05.mkv", "source_size": "392", "destination_dir": "/media/_es2sort/Final Table S01",
		"destination": "/media/_es2sort/Final Table S01/Final.Table.S01E05.mkv", "merge_count": "11",
		"reason": "consolidate duplicate season folders", "cleanup_extras": `[{"path":"/library/Final.Table.S01E06.720p.mkv","size":768}]`,
	}) +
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
	makefile := planGroupMakeTarget(t,
		map[string]string{
			"action": "move", "status": "apply", "hash": crossHash, "qbt_name": "Sheriff Country S02E05",
			"source": "/incoming/Sheriff.Country.S02E05.mp4", "source_size": "123", "destination_dir": "/media/_ws/Sheriff Country S02",
			"destination": "/media/_ws/Sheriff Country S02/Sheriff.Country.S02E05.mp4", "reason": "verified",
			"cleanup_extras": `[{"path":"/library/Sheriff.Country.S02E05.Fire.Country.S05E05.720p.mkv","size":768}]`,
		},
		map[string]string{
			"action": "move", "status": "apply", "hash": safeHash, "qbt_name": "Example S01E01",
			"source": "/incoming/Example.S01E01.mkv", "source_size": "123", "destination_dir": "/media/_as/Example S01",
			"destination": "/media/_as/Example S01/Example.S01E01.mkv", "reason": "verified", "cleanup_extras": "[]",
		},
	) +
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

func planGroupMakeTarget(t *testing.T, rows ...map[string]string) string {
	t.Helper()
	return "plan-sort-finished-qbt-current-stream:\n\t@" + planGroupCommand(t, rows...) + "\n"
}

func planGroupCommand(t *testing.T, rows ...map[string]string) string {
	t.Helper()
	payload, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	event := "MEDIAOPS_PLAN_GROUP\t" + string(payload)
	return "printf '%s\\n' " + testMakeShellQuote(event)
}

func testMakeShellQuote(value string) string {
	return "'" + strings.ReplaceAll(value, "'", "'\\''") + "'"
}

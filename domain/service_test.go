package domain

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"indexer/conf"
	"indexer/mediamount"
	"indexer/mediaops"
	"indexer/model"
)

func TestSuggestName(t *testing.T) {
	got := SuggestName("katainaka.no.ossan.kensei.ni.naru.S01.[12Ew0].[unc]")
	if got == "" || got == "katainaka.no.ossan.kensei.ni.naru.S01.[12Ew0].[unc]" {
		t.Fatalf("got=%q", got)
	}
}

func TestSuggestDetails(t *testing.T) {
	got := SuggestDetails("katainaka.no.ossan.kensei.ni.naru.S01.[12Ew0].[unc]")
	if got.CleanTitle == "" {
		t.Fatal("expected clean title")
	}
	if got.Season != "S01" {
		t.Fatalf("season=%q", got.Season)
	}
	if got.Episode != "12EW0" {
		t.Fatalf("episode=%q", got.Episode)
	}
	if got.Extras != "[12Ew0] [unc]" {
		t.Fatalf("extras=%q", got.Extras)
	}
	if !got.Changed {
		t.Fatal("expected changed suggestion")
	}
}

func TestSuggestPathPreservesSeasonIdentity(t *testing.T) {
	d := New(conf.Config{MoviesExts: []string{"mkv"}})
	for _, tc := range []struct {
		before, after string
		episodes      []string
	}{
		{"Beyond Times Gaze S02 [1of4Ew0]", "Beyond Times Gaze S02 [4Ew0]", []string{"01", "02", "03", "04"}},
		{"Beyond Times Gaze S02 [1of4Ew0]=unc", "Beyond Times Gaze S02 [3-4of4Ew0]=unc", []string{"03", "04"}},
		{"Guangyin Zhi Wai, Beyond Times Gaze S02 2026 [1of_w0]=check", "Guangyin Zhi Wai, Beyond Times Gaze S02 2026 [2of_w0]=check", []string{"01", "02"}},
		{"Beyond Times Gaze S02 [1of_w2]=unc", "Beyond Times Gaze S02 [3-3,6,8of_w2]=unc", []string{"03", "06", "08"}},
		{"Beyond Times Gaze S02 [1of_w0]", "Beyond Times Gaze S02 [2-2of_w0]", []string{"02"}},
		{"Beyond Times Gaze S02 [1of_w0]", "Beyond Times Gaze S02 [-2,4of_w0]", []string{"01", "02", "04"}},
	} {
		dir := filepath.Join(t.TempDir(), tc.before)
		if err := os.Mkdir(dir, 0700); err != nil {
			t.Fatal(err)
		}
		for _, ep := range tc.episodes {
			if err := os.WriteFile(filepath.Join(dir, "Beyond.Times.Gaze.S02E"+ep+".1080p.mkv"), []byte("x"), 0600); err != nil {
				t.Fatal(err)
			}
		}
		if got := d.SuggestPath(dir); got.Suggested != tc.after {
			t.Errorf("got %q, want %q", got.Suggested, tc.after)
		}
	}
}

func TestSuggestPathFullGate(t *testing.T) {
	d := New(conf.Config{MoviesExts: []string{"mkv"}})
	const base = "Umayuru Full Gate! S01 2026 [11of26Ew0]=check"
	dir := filepath.Join(t.TempDir(), base)
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	add := func(name string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name+".mkv"), []byte("x"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	add("[Bird] Umayuru - Full Gate! - 01v2 (1080p) [B51C7612]")
	add("[Bird] Umayuru - Full Gate! - 02 (1080p) [220365B0]")
	for _, ep := range strings.Fields("03 04 05 06 07 08 09 10 11 12 13") {
		add("Umayuru.S03E" + ep + ".1080p.YT")
	}
	if got := d.SuggestPath(dir); got.Suggested != "Umayuru Full Gate! S01 2026 [13of26Ew0]=check" {
		t.Errorf("incorrect mixed release suggestion: %+v", got)
	}
	for _, extra := range []string{"Umayuru.S01E14", "Umayuru.S03E27", "unrecognized"} {
		add(extra)
		if got := d.SuggestPath(dir); got.Suggested != base || got.Changed {
			t.Errorf("unsafe suggestion with %s: %+v", extra, got)
		}
		if err := os.Remove(filepath.Join(dir, extra+".mkv")); err != nil {
			t.Fatal(err)
		}
	}
}

func TestSuggestPathFromEpisodeFiles(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "messy")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{
		"Show.Name.S01E01.mkv",
		"Show.Name.S01E02.mkv",
		"Show.Name.S01E04.mkv",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	dom := New(conf.Config{MoviesExts: []string{"mkv"}})
	got := dom.SuggestPath(dir)
	if got.RuleSource == "basename heuristic" {
		t.Fatalf("expected directory rule source, got=%q", got.RuleSource)
	}
	if got.Suggested == "" || !strings.Contains(got.Suggested, "Show Name S01") {
		t.Fatalf("suggested=%q", got.Suggested)
	}
}

func TestValidateSortedMoveAcceptsCompletedAndStagingMarkers(t *testing.T) {
	root := t.TempDir()
	sorted := filepath.Join(root, "sorted")
	if err := os.MkdirAll(sorted, 0o755); err != nil {
		t.Fatal(err)
	}
	dom := New(conf.Config{SortedRoots: []string{sorted}})
	for _, name := range []string{
		"Show Name S01 [12Ew0]",
		"Show Name S01 [1-12of_w0]",
		"Show Name OVA [2Ew0]=raw",
		"Ichigo Aika, Strawberry Elegy S01 2026 [12Ew0]=unc",
		"Mr. Example S02 [12EwX]=cen",
		"Show Name S01 [12Ew0]=unc.mkv",
		"Blade Runner Black Out 2022 Movie 2017 [w0]",
		"Mr. Example 2020 [wX]=cen.mkv",
	} {
		if err := dom.ValidateSortedMove(filepath.Join(root, name), sorted); err != nil {
			t.Errorf("unexpected error for sorted marker %q: %v", name, err)
		}
	}
	for _, name := range []string{
		"Show Name S01", "Show Name S01=unc", "Show Name S01 [12Ew0]=unc=cen",
		"Show Name S01 [12Ew0]=unknown", "Show Name S01 [12Ew0]=check",
		"Show Name S01 [w0]", "Movie 2017 [w0]=check", "Movie 2017 [1080pw0]",
		"Movie 2017 [w]", "Movie 2017 [w0]=unc=cen",
		"Show S01 2020 [w0]", "Show S01E01 2020 [w0]",
	} {
		if err := dom.ValidateSortedMove(filepath.Join(root, name), sorted); err == nil {
			t.Errorf("expected validation error for %q", name)
		}
	}
}

func TestDoMoveUpdatesClickHousePathsAndRootKind(t *testing.T) {
	root := t.TempDir()
	sourceRoot := filepath.Join(root, "_as-new")
	destinationRoot := filepath.Join(root, "_as")
	source := filepath.Join(sourceRoot, "Show S01 [12Ew0]")
	destination := filepath.Join(destinationRoot, filepath.Base(source))
	if err := os.MkdirAll(source, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(destinationRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "Show S01E01.mkv"), []byte("fixture"), 0o644); err != nil {
		t.Fatal(err)
	}

	var queries []string
	statsPath := destination
	failInsertOnce := false
	failDeleteOnce := false
	failStatsOnce := false
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			http.Error(w, "read query", http.StatusInternalServerError)
			return
		}
		queries = append(queries, string(query))
		if strings.HasPrefix(string(query), "SELECT path, dir,") {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"path": filepath.Join(statsPath, "Show S01E01.mkv"), "size": 7, "modifiedAt": "1970-01-01 00:00:00.123",
			})
			return
		}
		if failStatsOnce && strings.HasPrefix(string(query), "ALTER TABLE entries UPDATE subtree_size") {
			failStatsOnce = false
			http.Error(w, "stats failed", http.StatusInternalServerError)
			return
		}
		if strings.HasPrefix(string(query), "SELECT ancestor,") {
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ancestor": statsPath, "subtreeSize": 7, "subtreeFiles": 1, "subtreeDirs": 0,
			})
			return
		}
		if failInsertOnce && strings.HasPrefix(string(query), "INSERT INTO entries") {
			failInsertOnce = false
			http.Error(w, "insert failed", http.StatusInternalServerError)
			return
		}
		if failDeleteOnce && strings.HasPrefix(string(query), "ALTER TABLE entries DELETE WHERE") {
			failDeleteOnce = false
			http.Error(w, "delete failed", http.StatusInternalServerError)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer clickhouse.Close()
	cfg := conf.Config{
		MediaOpsDB:    filepath.Join(root, "progress.sqlite"),
		UnsortedRoots: []string{sourceRoot},
		SortedRoots:   []string{destinationRoot},
		ClickHouseURL: clickhouse.URL,
		ClickHouseDB:  "indexer",
	}
	dom := &Domain{
		Cfg:             cfg,
		Store:           model.NewStore(cfg, clickhouse.Client()),
		mediaMountGuard: mediamount.New(""),
		mediaMountPins:  map[string]*mediamount.PinnedPath{},
	}
	store, err := dom.mediaOpsStore()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.UpsertPlan(mediaops.Run{ID: "sort", Task: "qbt-sort", Status: "running"},
		[]mediaops.PlanItem{{ID: "one", State: "pending"}}); err != nil {
		t.Fatal(err)
	}
	if err := store.RecordMoveScoped("sort", "one", filepath.Join(root, "episode.mkv"),
		filepath.Join(source, "Show S01E01.mkv"), source); err != nil {
		t.Fatal(err)
	}
	moves, err := store.PendingMoves(1)
	if err != nil || len(moves) != 1 {
		t.Fatalf("pending moves: %v %v", moves, err)
	}
	if err := store.MarkMovesIndexed(moves); err != nil {
		t.Fatal(err)
	}
	checkScope := func(want string) {
		t.Helper()
		job, err := store.NextFollowUp("english-subtitles")
		if err != nil || job.Scope != want {
			t.Fatalf("subtitle scope = %q, want %q: %v", job.Scope, want, err)
		}
	}
	oldPath := filepath.Join(source, "Show S01E01.mkv")
	item := mediaops.PlanItem{ID: mediaIntegrityItemID(oldPath, 7, 123), SourcePath: oldPath,
		SizeBytes: 7, FileModifiedAt: 123, State: "pending"}
	run := mediaops.Run{ID: "verify", Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue}
	if _, ok, err := store.EnqueueRunWithItemsUnique(run, []mediaops.PlanItem{item}); err != nil || !ok {
		t.Fatal(ok, err)
	}
	if err := dom.executeManageTask(&ManageTask{Action: "move", SrcPath: source, DstDir: destinationRoot, DstPath: destination}); err != nil {
		t.Fatal(err)
	}
	checkScope(destination)
	if _, err := os.Stat(destination); err != nil {
		t.Fatalf("destination folder missing after move: %v", err)
	}
	if _, err := os.Stat(source); !os.IsNotExist(err) {
		t.Fatalf("source folder remains after move: err=%v", err)
	}
	if len(queries) != 5 || !strings.Contains(queries[4], "WHERE path = '"+destination+"'") {
		t.Fatalf("expected scoped lookup after path and stats updates: %v", queries)
	}
	if got, err := store.ClaimIntegrityItem(run.ID, item); err != nil || got.SourcePath != filepath.Join(destination, "Show S01E01.mkv") {
		t.Fatalf("worker claimed %q after managed move: %v", got.SourcePath, err)
	}
	for _, path := range []string{sourceRoot, destinationRoot, destination} {
		if !strings.Contains(queries[2], "'"+path+"'") {
			t.Fatalf("missing stats for %s: %s", path, queries[2])
		}
	}
	if !strings.Contains(queries[3], "subtree_files = multiIf(path = '"+destination+"', 1,") ||
		!strings.Contains(queries[3], "subtree_size = multiIf(path = '"+destination+"', 7,") {
		t.Fatalf("moved folder retained stale stats: %s", queries[3])
	}
	for _, expected := range []string{"INSERT INTO entries", destination, destinationRoot, "'sorted'"} {
		if !strings.Contains(queries[0], expected) {
			t.Fatalf("destination index update missing %q: %s", expected, queries[0])
		}
	}
	for _, expected := range []string{"ALTER TABLE entries DELETE WHERE", source} {
		if !strings.Contains(queries[1], expected) {
			t.Fatalf("source index cleanup missing %q: %s", expected, queries[1])
		}
	}
	queries = nil
	failDeleteOnce = true
	if err := dom.executeManageTask(&ManageTask{Action: "move", SrcPath: destination, DstDir: sourceRoot, DstPath: source}); err == nil {
		t.Fatal("expected a ClickHouse delete failure during the reverse move")
	}
	if _, err := os.Stat(destination); err != nil {
		t.Fatalf("failed partial index update did not roll the folder back to its prior location: %v", err)
	}
	if _, err := os.Stat(source); !os.IsNotExist(err) {
		t.Fatalf("failed partial index update left a folder at the unindexed destination: err=%v", err)
	}
	if len(queries) != 4 {
		t.Fatalf("expected failed update and compensating insert/delete, got %d requests: %#v", len(queries), queries)
	}
	if !strings.HasPrefix(queries[2], "INSERT INTO entries") || !strings.Contains(queries[2], destination) ||
		!strings.HasPrefix(queries[3], "ALTER TABLE entries DELETE WHERE") || !strings.Contains(queries[3], source) {
		t.Fatalf("expected compensating index move back to the original path, got %#v", queries[2:])
	}

	failInsertOnce = true
	if err := dom.doMove(destination, sourceRoot, source); err == nil {
		t.Fatal("expected a ClickHouse insert failure during the reverse move")
	}
	if _, err := os.Stat(destination); err != nil {
		t.Fatalf("failed index insert did not roll the folder back to its prior location: %v", err)
	}
	if _, err := os.Stat(source); !os.IsNotExist(err) {
		t.Fatalf("failed index insert left a folder at the unindexed destination: err=%v", err)
	}
	if len(queries) != 7 {
		t.Fatalf("expected failed insert and compensating index move, got %d requests: %#v", len(queries), queries)
	}
	failStatsOnce = true
	if err := dom.doMove(destination, sourceRoot, source); err == nil || failStatsOnce {
		t.Fatal("expected a failed stats update during the reverse move")
	}
	if _, err := os.Stat(filepath.Join(destination, "Show S01E01.mkv")); err != nil {
		t.Fatalf("stats failure did not restore the moved file: %v", err)
	}
	if _, err := os.Stat(source); !os.IsNotExist(err) {
		t.Fatalf("stats failure left an unexpected second path: %v", err)
	}
	checkScope(destination)
	renamed := filepath.Join(destinationRoot, "Show S01 2025 [12Ew0]")
	queries = nil
	statsPath = renamed
	if err := dom.executeManageTask(&ManageTask{Action: "rename", SrcPath: destination, DstPath: renamed}); err != nil {
		t.Fatal(err)
	}
	checkScope(renamed)
	if len(queries) < 4 || !strings.Contains(queries[2], "ARRAY JOIN ['"+renamed+"']") ||
		!strings.Contains(queries[3], "subtree_files = multiIf(path = '"+renamed+"', 1,") {
		t.Fatalf("folder rename did not refresh just the renamed scope: %d requests", len(queries))
	}
	failStatsOnce = true
	statsPath = destination
	queries = nil
	if err := dom.doRename(renamed, destination); err == nil || failStatsOnce {
		t.Fatal("expected a failed stats refresh on rename")
	}
	if len(queries) != 6 || !strings.Contains(queries[5], "DELETE WHERE path = '"+destination+"'") {
		t.Fatal("missing compensating index rename")
	}
	if _, err := os.Stat(filepath.Join(renamed, "Show S01E01.mkv")); err != nil {
		t.Fatal(err)
	}
	checkScope(renamed)
}

func TestQueueCategorizeRejectsOutsideRoots(t *testing.T) {
	root := t.TempDir()
	dom := New(conf.Config{
		Password:      "secret",
		UnsortedRoots: []string{root},
		MoviesExts:    []string{"mkv"},
	})
	_, err := dom.QueueCategorize("secret", filepath.Join(root, "..", "outside"), CategorizeOptions{})
	if err == nil {
		t.Fatal("expected outside-roots validation error")
	}
}

func TestStartReindexFailsWithoutAccessibleRoots(t *testing.T) {
	dom := New(conf.Config{
		Password:      "secret",
		UnsortedRoots: []string{"/definitely/not/there"},
	})
	res, started := dom.StartReindex("")
	if started {
		t.Fatal("expected reindex not to start")
	}
	if res.OK || !strings.Contains(strings.ToLower(res.Message), "no configured roots") {
		t.Fatalf("unexpected response: %+v", res)
	}
}

func TestLoadResumeStateSkipsBlankAndTruncatedLines(t *testing.T) {
	dir := t.TempDir()
	oldWd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = os.Chdir(oldWd) }()
	if err := os.Chdir(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll("_tmpdb", 0o755); err != nil {
		t.Fatal(err)
	}
	lines := "\n" +
		`{"path":"/root/a.mkv","dir":"/root","base":"a.mkv","ext":".mkv","root":"/root","rootKind":"unsorted","is_dir":0,"size":1,"modified_at":"2026-05-21T00:00:00Z","fingerprint":"x","content":"a mkv"}` + "\n" +
		"{"
	if err := os.WriteFile(filepath.Join("_tmpdb", "reindex_entries.jsonl"), []byte(lines), 0o644); err != nil {
		t.Fatal(err)
	}
	dom := New(conf.Config{Password: "secret"})
	entries, processed, _, err := dom.loadResumeState("", nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || len(processed) != 1 {
		t.Fatalf("entries=%d processed=%d", len(entries), len(processed))
	}
}

func TestBootstrapLoadsLastStatus(t *testing.T) {
	dir := t.TempDir()
	oldWd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = os.Chdir(oldWd) }()
	if err := os.Chdir(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll("_tmpdb", 0o755); err != nil {
		t.Fatal(err)
	}
	want := Status{
		WorkerCount:    4,
		ActiveWorkers:  0,
		EstimatedRoots: 42,
		TotalRoots:     42,
		Files:          123,
		Directories:    45,
		TotalBytes:     987654321,
		ProcessedBytes: 987654321,
		ProgressPct:    100,
		Running:        false,
		Resumed:        false,
	}
	raw, err := json.Marshal(want)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join("_tmpdb", "last_reindex_status.json"), raw, 0o644); err != nil {
		t.Fatal(err)
	}
	got := New(conf.Config{Password: "secret"}).Status()
	if got.TotalRoots != want.TotalRoots || got.WorkerCount != want.WorkerCount || got.TotalBytes != want.TotalBytes {
		t.Fatalf("got=%+v want=%+v", got, want)
	}
}

func TestManageQueueStateRoundTrip(t *testing.T) {
	dir := t.TempDir()
	oldWd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = os.Chdir(oldWd) }()
	if err := os.Chdir(dir); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll("_tmpdb", 0o755); err != nil {
		t.Fatal(err)
	}
	dom := &Domain{Cfg: conf.Config{Password: "secret"}}
	dom.manageCond = sync.NewCond(&dom.manageMu)
	dom.manageQueue = []*ManageTask{
		{ID: "q1", Action: "rename", Status: "queued", SrcPath: "/a", DstPath: "/b"},
		{ID: "q2", Action: "move", Status: "queued", SrcPath: "/c", DstDir: "/dst", DstPath: "/dst/c"},
	}
	dom.manageRunning = map[string]*ManageTask{
		"r1": {ID: "r1", Action: "categorize", Status: "running", SrcPath: "/x", WatchedCount: 2},
		"r2": {ID: "r2", Action: "rename", Status: "running", SrcPath: "/m", DstPath: "/n"},
	}
	if err := dom.saveManageQueueStateLocked(); err != nil {
		t.Fatal(err)
	}

	loaded := &Domain{Cfg: conf.Config{Password: "secret"}}
	loaded.manageCond = sync.NewCond(&loaded.manageMu)
	if err := loaded.loadManageQueueState(); err != nil {
		t.Fatal(err)
	}
	status := loaded.ManageStatus()
	if status.Running.ID != "" {
		t.Fatalf("expected no running task after restore, got %+v", status.Running)
	}
	if len(status.RunningTasks) != 0 {
		t.Fatalf("expected no running tasks after restore, got %+v", status.RunningTasks)
	}
	if len(status.Queued) != 4 {
		t.Fatalf("expected 4 queued tasks after restore, got %+v", status.Queued)
	}
	if status.Queued[0].ID != "r1" || status.Queued[0].Status != "queued" {
		t.Fatalf("expected previous running task to be requeued first, got %+v", status.Queued[0])
	}
	if status.Queued[1].ID != "r2" || status.Queued[1].Status != "queued" {
		t.Fatalf("expected second running task to be requeued next, got %+v", status.Queued[1])
	}
}

func TestManageTaskMountKeys(t *testing.T) {
	dom := &Domain{}
	task := &ManageTask{
		SrcPath: "/mnt/a/src/show",
		DstDir:  "/mnt/b/dst",
		DstPath: "/mnt/b/dst/show",
	}
	got := dom.taskMountKeys(task, map[string][]string{
		"/mnt/a": {"rw"},
		"/mnt/b": {"rw"},
	})
	if len(got) != 2 || got[0] != "/mnt/a" || got[1] != "/mnt/b" {
		t.Fatalf("unexpected mount keys: %+v", got)
	}
}

func TestCanRunManageTaskLocked(t *testing.T) {
	dom := &Domain{manageMounts: map[string]int{"/mnt/a": 1}}
	mounts := map[string][]string{
		"/mnt/a": {"rw"},
		"/mnt/b": {"rw"},
	}
	if dom.canRunManageTaskLocked(&ManageTask{SrcPath: "/mnt/a/file"}, mounts) {
		t.Fatal("expected same-mount task to be blocked")
	}
	if !dom.canRunManageTaskLocked(&ManageTask{SrcPath: "/mnt/b/file"}, mounts) {
		t.Fatal("expected different-mount task to be allowed")
	}
}

func TestCancelManageTask(t *testing.T) {
	dom := &Domain{}
	dom.manageCond = sync.NewCond(&dom.manageMu)
	dom.manageQueue = []*ManageTask{
		{ID: "q1", Action: "rename", Status: "queued", SrcPath: "/a", DstPath: "/b"},
		{ID: "q2", Action: "delete", Status: "queued", SrcPath: "/c"},
	}
	res, err := dom.CancelManageTask("q1")
	if err != nil {
		t.Fatal(err)
	}
	if !res.OK || len(dom.manageQueue) != 1 || dom.manageQueue[0].ID != "q2" {
		t.Fatalf("unexpected cancel result: %+v queue=%+v", res, dom.manageQueue)
	}
}

func TestParseCategorizePreview(t *testing.T) {
	raw := "Detected episodic video files: 3\nDetected groups: 1\nPlanned moves/renames: 2\n\nA.mkv -> Folder/A.mkv\nB.srt -> Folder/B.srt\n\nAmbiguous subtitles skipped:\nV.mkv :: Subs/1.srt, Subs/2.srt\n... preview truncated ...\n"
	got := parseCategorizePreview("/root/x", raw)
	if got.DetectedVideoFiles != 3 || got.DetectedGroups != 1 || got.PlannedMoves != 2 {
		t.Fatalf("unexpected summary: %+v", got)
	}
	if len(got.Operations) != 2 {
		t.Fatalf("operations=%d", len(got.Operations))
	}
	if got.VideoMoves != 1 || got.SubtitleMoves != 1 || got.AuxiliaryMoves != 0 {
		t.Fatalf("unexpected move-kind counts: %+v", got)
	}
	if len(got.Groups) != 1 || got.Groups[0].TargetDir != "Folder" || got.Groups[0].Count != 2 {
		t.Fatalf("unexpected groups: %+v", got.Groups)
	}
	if got.Operations[0].Kind != "video" || got.Operations[1].Kind != "subtitle" {
		t.Fatalf("unexpected operation kinds: %+v", got.Operations)
	}
	if !got.Truncated {
		t.Fatal("expected truncated=true")
	}
	if len(got.AmbiguousSubtitles) != 1 || got.AmbiguousSubtitles[0].Video != "V.mkv" {
		t.Fatalf("unexpected ambiguous subtitles: %+v", got.AmbiguousSubtitles)
	}
}

func TestParseCategorizeApplySummary(t *testing.T) {
	raw := "Removed auxiliary files: 4\nRemoved Screens directories: 2\nCreating target directories...\nMoving files...\nCompleted. moved=15 skipped_existing=3\nRemoved empty directories: 7\n"
	got := parseCategorizeApplySummary(raw)
	if got.RemovedAuxFiles != 4 || got.RemovedScreensDirs != 2 || got.Moved != 15 || got.SkippedExisting != 3 || got.RemovedEmptyDirs != 7 {
		t.Fatalf("unexpected apply summary: %+v", got)
	}
	msg := formatCategorizeApplySummary("/root/x", got, raw)
	if !strings.Contains(msg, "moved=15") || !strings.Contains(msg, "removed_empty_dirs=7") {
		t.Fatalf("unexpected formatted message: %s", msg)
	}
}

func TestSuggestSubtitleRename(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "Summer Strike S01 KOREAN [12Ew0]", "Subs", "Summer.Strike.S01E01.KOREAN.WEBRip.x264-KOREA[eztv.re]")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	sub := filepath.Join(dir, "2_English.srt")
	if err := os.WriteFile(sub, []byte("1"), 0o644); err != nil {
		t.Fatal(err)
	}
	dom := New(conf.Config{
		Password:      "secret",
		UnsortedRoots: []string{root},
		SubtitleExts:  []string{"srt"},
	})
	got, err := dom.SuggestSubtitleRename(sub)
	if err != nil {
		t.Fatal(err)
	}
	want := filepath.Join(dir, "Summer.Strike.S01E01.KOREAN.WEBRip.x264-KOREA[eztv.re].en.srt")
	if got != want {
		t.Fatalf("got=%q want=%q", got, want)
	}
}

func TestScanSubtitleRenameCandidates(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "Summer Strike S01 KOREAN [12Ew0]", "Subs", "Summer.Strike.S01E01.KOREAN.WEBRip.x264-KOREA[eztv.re]")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"2_English.srt", "already.ok.en.srt"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("1"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	dom := New(conf.Config{
		Password:      "secret",
		UnsortedRoots: []string{root},
		SubtitleExts:  []string{"srt"},
	})
	rows, err := dom.ScanSubtitleRenameCandidates(root, 50)
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) == 0 {
		t.Fatal("expected subtitle rename candidates")
	}
	if rows[0].Suggested == "" || !strings.HasSuffix(rows[0].Suggested, ".srt") {
		t.Fatalf("unexpected row=%+v", rows[0])
	}
}

func TestQuickFingerprintStable(t *testing.T) {
	dir := t.TempDir()
	path1 := filepath.Join(dir, "a.bin")
	path2 := filepath.Join(dir, "b.bin")
	data := bytes.Repeat([]byte("abc123XYZ"), 300000)
	if err := os.WriteFile(path1, data, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path2, data, 0o644); err != nil {
		t.Fatal(err)
	}
	fp1 := QuickFingerprint(path1, int64(len(data)))
	fp2 := QuickFingerprint(path2, int64(len(data)))
	if fp1 == "" || fp1 != fp2 {
		t.Fatalf("fp1=%q fp2=%q", fp1, fp2)
	}
}

func TestDiffCounts(t *testing.T) {
	added, removed, renamed := DiffCounts(
		map[string]string{"/old/a": "fp1", "/old/b": "fp2"},
		map[string]string{"/new/a": "fp1", "/old/b": "fp2", "/old/c": "fp3"},
	)
	if added != 2 || removed != 1 || renamed != 1 {
		t.Fatalf("added=%d removed=%d renamed=%d", added, removed, renamed)
	}
}

func TestCollectSubtree(t *testing.T) {
	entries := []model.FileEntry{
		{Path: "/root", Dir: "/", IsDir: 1},
		{Path: "/root/sub", Dir: "/root", IsDir: 1},
		{Path: "/root/sub/file.mkv", Dir: "/root/sub", IsDir: 0},
	}
	got := collectSubtree(indexEntries(entries), "/root")
	if len(got) != 3 {
		t.Fatalf("len=%d", len(got))
	}
}

func TestSameModTime(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Millisecond)
	if !sameModTime(now, now) {
		t.Fatal("expected same modtime")
	}
}

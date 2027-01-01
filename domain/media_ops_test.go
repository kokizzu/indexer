package domain

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"indexer/conf"
	"indexer/mediaops"
	"indexer/model"
)

func TestWesternImportSelection(t *testing.T) {
	root := filepath.Join(t.TempDir(), "_ws2sort")
	d := &Domain{Cfg: conf.Config{UnsortedRoots: []string{root}}}
	folder := filepath.Join(root, "The Bodies On The Bridge S01 [1of_w0]")
	for _, bad := range []string{root, folder + "/nested", root + "/../elsewhere", "/"} {
		if d.westernImportScope(bad) {
			t.Fatal("unsafe destination", bad)
		}
	}
	if !d.westernImportScope(folder) {
		t.Fatal("expected one staged season")
	}
}

func TestMediaOpsMountPreflightBatchesMoreThanLimit(t *testing.T) {
	d := New(conf.Config{})
	root := t.TempDir()
	paths := make([]string, 257)
	for i := range paths {
		paths[i] = filepath.Join(root, strconv.Itoa(i), "video.mkv")
	}
	if err := d.checkMediaOpsMounts(paths, true); err != nil {
		t.Fatalf("checkMediaOpsMounts(257 paths) error = %v", err)
	}
}

func TestMediaOpsMoveRefreshesDestinationSubtreeIncrementally(t *testing.T) {
	root := t.TempDir()
	scope := filepath.Join(root, "Example S01 [1of_w0]")
	if err := os.MkdirAll(scope, 0o700); err != nil {
		t.Fatal(err)
	}
	video := filepath.Join(scope, "Example S01E01.mkv")
	if err := os.WriteFile(video, []byte("fixture video payload"), 0o600); err != nil {
		t.Fatal(err)
	}

	var requests []string
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		requests = append(requests, string(query))
		if strings.Contains(string(query), "UPDATE path =") {
			http.Error(w, "Cannot UPDATE key column `path`", http.StatusInternalServerError)
			return
		}
		if strings.HasPrefix(string(query), "SELECT ancestor,") {
			_, _ = io.WriteString(w, `{"ancestor":"`+root+`","subtreeSize":21,"subtreeFiles":1,"subtreeDirs":1}`)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer clickhouse.Close()

	ops, err := mediaops.Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer ops.Close()
	const runID = "run-scoped-refresh"
	const itemID = "0123456789abcdef0123456789abcdef01234567"
	if err := ops.UpsertPlan(mediaops.Run{ID: runID, Task: "qbt-sort", Status: "running"}, []mediaops.PlanItem{{
		ID: itemID, Title: "Example S01E01", State: "pending", SourcePath: "/incoming/Example S01E01.mkv",
		DestinationPath: video, DestinationScope: scope,
	}}); err != nil {
		t.Fatal(err)
	}
	if err := ops.RecordMoveScoped(runID, itemID, "/incoming/Example S01E01.mkv", video, scope); err != nil {
		t.Fatal(err)
	}

	d := New(conf.Config{HnimeRoot: root, MoviesExts: []string{"mkv"}})
	d.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	if err := d.syncMediaOpsMoves(ops); err != nil {
		t.Fatal(err)
	}
	moves, err := ops.PendingMoves(10)
	if err != nil || len(moves) != 0 {
		t.Fatalf("pending moves=%+v err=%v", moves, err)
	}
	if len(requests) != 6 {
		t.Fatalf("expected source delete, scoped load/delete/insert, and ancestor stats query/update; got %d requests: %#v", len(requests), requests)
	}
	if !strings.Contains(requests[0], "ALTER TABLE entries DELETE WHERE") || !strings.Contains(requests[0], modelSQLQuote("/incoming/Example S01E01.mkv")) {
		t.Fatalf("source entries were not removed without updating the ClickHouse key column: %s", requests[0])
	}
	if !strings.Contains(requests[1], "WHERE path = "+modelSQLQuote(scope)+" OR startsWith(path, concat("+modelSQLQuote(scope)+", '/'))") {
		t.Fatalf("existing-entry read was not scoped to the destination: %s", requests[1])
	}
	if !strings.Contains(requests[2], "ALTER TABLE entries DELETE WHERE") || !strings.Contains(requests[2], modelSQLQuote(scope)) {
		t.Fatalf("replacement delete was not scoped: %s", requests[2])
	}
	if !strings.Contains(requests[3], `"path":"`+video+`"`) || !strings.Contains(requests[3], `"rootKind":"hnime"`) {
		t.Fatalf("moved video was not reinserted under its final root: %s", requests[3])
	}
	if !strings.HasPrefix(requests[4], "SELECT ancestor,") || !strings.Contains(requests[5], "UPDATE subtree_size") {
		t.Fatalf("ancestor directory summaries not refreshed: %#v", requests[4:])
	}
}

func TestMediaOpsMoveSyncContinuesPastUnconfiguredDestination(t *testing.T) {
	root := t.TempDir()
	validScope := filepath.Join(root, "Example S01 [1of_w0]")
	if err := os.MkdirAll(validScope, 0o700); err != nil {
		t.Fatal(err)
	}
	validVideo := filepath.Join(validScope, "Example S01E01.mkv")
	if err := os.WriteFile(validVideo, []byte("fixture video payload"), 0o600); err != nil {
		t.Fatal(err)
	}
	blockedScope := filepath.Join(t.TempDir(), "Outside S01 [1of_w0]")

	var requests []string
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			http.Error(w, "bad request", http.StatusInternalServerError)
			return
		}
		requests = append(requests, string(query))
		if strings.HasPrefix(string(query), "SELECT ancestor,") {
			_, _ = io.WriteString(w, `{"ancestor":"`+root+`","subtreeSize":21,"subtreeFiles":1,"subtreeDirs":1}`)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer clickhouse.Close()

	ops, err := mediaops.Open(filepath.Join(t.TempDir(), "progress.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer ops.Close()
	for _, item := range []struct {
		id, source, destination, scope string
	}{
		{"valid", filepath.Join(root, "incoming", "Example S01E01.mkv"), validVideo, validScope},
		{"blocked", filepath.Join(root, "incoming", "Outside S01E01.mkv"), filepath.Join(blockedScope, "Outside S01E01.mkv"), blockedScope},
	} {
		if err := ops.UpsertPlan(mediaops.Run{ID: "mixed-scope-sync", Task: "external-path-change", Status: "completed"}, []mediaops.PlanItem{{
			ID: item.id, Title: item.id, State: "pending", SourcePath: item.source,
			DestinationPath: item.destination, DestinationScope: item.scope,
		}}); err != nil {
			t.Fatal(err)
		}
		if err := ops.RecordMoveScoped("mixed-scope-sync", item.id, item.source, item.destination, item.scope); err != nil {
			t.Fatal(err)
		}
	}

	d := New(conf.Config{
		MediaOpsDB: filepath.Join(t.TempDir(), "unused.sqlite"), ClickHouseURL: clickhouse.URL,
		SortedRoots: []string{root}, MoviesExts: []string{"mkv"},
	})
	d.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	err = d.syncMediaOpsMoves(ops)
	if err == nil || !strings.Contains(err.Error(), "outside configured index roots") {
		t.Fatalf("sync error = %v, want blocked-scope error", err)
	}

	pending, err := ops.PendingMoves(10)
	if err != nil {
		t.Fatal(err)
	}
	if len(pending) != 1 || pending[0].ItemID != "blocked" {
		t.Fatalf("pending moves = %+v, want only blocked receipt", pending)
	}
	allQueries := strings.Join(requests, "\n")
	if !strings.Contains(allQueries, modelSQLQuote(filepath.Join(root, "incoming", "Example S01E01.mkv"))) ||
		strings.Contains(allQueries, modelSQLQuote(filepath.Join(root, "incoming", "Outside S01E01.mkv"))) {
		t.Fatalf("valid move was not independently synced, or blocked path was touched: %s", allQueries)
	}
}

func TestRootsIncludesCanonicalHnimeRoot(t *testing.T) {
	root := t.TempDir()
	d := New(conf.Config{HnimeRoot: root})

	got := d.Roots("")
	if len(got) != 1 || got[0] != (RootInfo{Path: root, Kind: "hnime"}) {
		t.Fatalf("Roots()=%#v, want only the Hnime root %q", got, root)
	}
}

func TestRecordExternalMediaOpsMoveRefreshesOneScopeAndIsIdempotent(t *testing.T) {
	root := t.TempDir()
	source := filepath.Join(root, "Example S01 [old]")
	scope := filepath.Join(root, "Example S01 [1of_w0]")
	if err := os.MkdirAll(scope, 0o700); err != nil {
		t.Fatal(err)
	}
	video := filepath.Join(scope, "Example S01E01.mkv")
	if err := os.WriteFile(video, []byte("fixture video payload"), 0o600); err != nil {
		t.Fatal(err)
	}

	var requests []string
	var requestsMu sync.Mutex
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		requestsMu.Lock()
		requests = append(requests, string(query))
		requestsMu.Unlock()
		if strings.HasPrefix(string(query), "SELECT ancestor,") {
			_, _ = io.WriteString(w, `{"ancestor":"`+root+`","subtreeSize":21,"subtreeFiles":1,"subtreeDirs":1}`)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer clickhouse.Close()

	d := New(conf.Config{
		MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), ClickHouseURL: clickhouse.URL,
		SortedRoots: []string{root}, MoviesExts: []string{"mkv"},
	})
	d.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	deadline := time.Now().Add(2 * time.Second)
	for attempt := 0; attempt < 2; attempt++ {
		if _, err := d.RecordExternalMediaOpsMove(source, scope, scope); err != nil {
			t.Fatal(err)
		}
		for time.Now().Before(deadline) {
			snapshot, err := d.MediaOpsStatus()
			if err != nil {
				t.Fatal(err)
			}
			if snapshot.PendingSync == 0 {
				break
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	requestsMu.Lock()
	requestCount := len(requests)
	requestsMu.Unlock()
	if requestCount != 6 {
		t.Fatalf("same external move should refresh only its destination scope once; requests=%d", requestCount)
	}
}

func TestRecordExternalMediaOpsDeleteRefreshesIndexAndIsIdempotent(t *testing.T) {
	root := t.TempDir()
	source := filepath.Join(root, "deleted-duplicate.mkv")
	if err := os.MkdirAll(root, 0o700); err != nil {
		t.Fatal(err)
	}

	var requests []string
	var requestsMu sync.Mutex
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		query, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			http.Error(w, "bad request", http.StatusInternalServerError)
			return
		}
		requestsMu.Lock()
		requests = append(requests, string(query))
		requestsMu.Unlock()
		if strings.HasPrefix(string(query), "SELECT ancestor,") {
			_, _ = io.WriteString(w, `{"ancestor":"`+root+`","subtreeSize":0,"subtreeFiles":0,"subtreeDirs":0}`)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer clickhouse.Close()

	d := New(conf.Config{
		MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), ClickHouseURL: clickhouse.URL,
		SortedRoots: []string{root}, MoviesExts: []string{"mkv"},
	})
	d.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	for attempt := 0; attempt < 2; attempt++ {
		if _, err := d.RecordExternalMediaOpsDelete(source); err != nil {
			t.Fatal(err)
		}
		deadline := time.Now().Add(2 * time.Second)
		for time.Now().Before(deadline) {
			snapshot, err := d.MediaOpsStatus()
			if err != nil {
				t.Fatal(err)
			}
			if snapshot.PendingSync == 0 {
				break
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	requestsMu.Lock()
	defer requestsMu.Unlock()
	if len(requests) != 3 {
		t.Fatalf("same external deletion should remove one indexed path and refresh its parent once; requests=%d", len(requests))
	}
	if !strings.HasPrefix(requests[0], "ALTER TABLE entries DELETE WHERE") || !strings.Contains(requests[0], modelSQLQuote(source)) {
		t.Fatalf("deleted source was not removed from ClickHouse: %s", requests[0])
	}
}

func TestMediaLibrarySnapshotCachesOnePlanSnapshotUntilInvalidated(t *testing.T) {
	queries := 0
	var queryBodies []string
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		queries++
		query, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			http.Error(w, "bad request", http.StatusInternalServerError)
			return
		}
		queryBodies = append(queryBodies, string(query))
		_, _ = io.WriteString(w, `{"path":"/library/Show S01 [1of_w0]","dir":"/library","base":"Show S01 [1of_w0]","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`)
	}))
	defer clickhouse.Close()
	d := New(conf.Config{MoviesExts: []string{"mkv"}})
	d.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	for attempt := 0; attempt < 2; attempt++ {
		entries, err := d.MediaLibrarySnapshot([]string{"/library"})
		if err != nil || len(entries) != 1 {
			t.Fatalf("snapshot %d entries=%+v err=%v", attempt, entries, err)
		}
	}
	if queries != 1 {
		t.Fatalf("identical planning snapshot made %d ClickHouse reads, want one", queries)
	}
	d.invalidateMediaLibrarySnapshot()
	if _, err := d.MediaLibrarySnapshot([]string{"/library"}); err != nil {
		t.Fatal(err)
	}
	if queries != 2 {
		t.Fatalf("invalidated snapshot made %d ClickHouse reads, want two", queries)
	}
	if _, err := d.MediaLibrarySnapshotForTitleHints([]string{"/library"}, []string{"Show S01"}); err != nil {
		t.Fatal(err)
	}
	if _, err := d.MediaLibrarySnapshotForTitleHints([]string{"/library"}, []string{"show-s01"}); err != nil {
		t.Fatal(err)
	}
	if queries != 3 {
		t.Fatalf("normalized-equivalent title hints should share one cached query, got %d reads", queries)
	}
	if _, err := d.MediaLibrarySnapshotForTitleHints([]string{"/library"}, []string{"Other Show"}); err != nil {
		t.Fatal(err)
	}
	if queries != 4 {
		t.Fatalf("different title hints reused an incompatible cache entry, got %d reads", queries)
	}
	if !strings.Contains(queryBodies[0], "startsWith(path, concat('/library', '/'))") || !strings.Contains(queryBodies[2], "matchingSubtrees AS (") {
		t.Fatalf("full/selective snapshots used unexpected SQL: %q", queryBodies)
	}
}

func modelSQLQuote(value string) string {
	return "'" + strings.ReplaceAll(value, "'", "''") + "'"
}

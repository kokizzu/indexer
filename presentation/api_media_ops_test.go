package presentation

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"indexer/conf"
	"indexer/domain"
	"indexer/mediaops"
	"indexer/model"
)

func TestMediaOpsProgressRouteReturnsEmptySnapshot(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MoviesExts: []string{"mkv", "mp4"}})
	app := (&WebServer{Domain: dom}).App()
	res, err := app.Test(httptest.NewRequest("GET", "/api/media-ops/progress", nil))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	body, err := io.ReadAll(res.Body)
	if err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != 200 || !strings.Contains(string(body), `"items":[]`) || !strings.Contains(string(body), `"pendingIndexSync":0`) {
		t.Fatalf("status=%d body=%s", res.StatusCode, body)
	}
}

func TestMediaOpsProgressRouteReturnsSelectedRunDetails(t *testing.T) {
	dbPath := filepath.Join(t.TempDir(), "progress.sqlite")
	store, err := mediaops.Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	const runID = "integrity-check-selected"
	const itemID = "abc123"
	if err := store.StartRun(mediaops.Run{ID: runID, Task: "full-video-decode", QueueName: "integrity-check", Status: "running", Phase: "full-decode", Activity: "Decoding example"}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpsertPlan(mediaops.Run{
		ID: runID, Task: "full-video-decode", QueueName: "integrity-check", Status: "completed",
	}, []mediaops.PlanItem{{
		ID: itemID, Title: "Example S01E01.mkv", State: "verified", SourcePath: "/library/Example S01E01.mkv",
		SizeBytes: 123, FileModifiedAt: 456, Reason: "Full video decode passed",
	}}); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateRun(runID, mediaops.Run{Status: "completed", Phase: "completed", Activity: "Decode finished"}); err != nil {
		t.Fatal(err)
	}
	if err := store.Close(); err != nil {
		t.Fatal(err)
	}

	dom := domain.New(conf.Config{MediaOpsDB: dbPath})
	app := (&WebServer{Domain: dom}).App()
	res, err := app.Test(httptest.NewRequest(http.MethodGet, "/api/media-ops/progress?runId="+runID, nil))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	var snapshot mediaops.Snapshot
	if err := json.NewDecoder(res.Body).Decode(&snapshot); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusOK || snapshot.Run.ID != runID || snapshot.Run.Verified != 1 || len(snapshot.Items) != 1 || snapshot.Items[0].State != "verified" || len(snapshot.Steps) != 1 || snapshot.Steps[0].Phase != "full-decode" || snapshot.Steps[0].FinishedAt.IsZero() {
		t.Fatalf("status=%d snapshot=%+v", res.StatusCode, snapshot)
	}
}

func TestMediaOpsProgressRouteReturnsNotFoundForUnknownRun(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	res, err := app.Test(httptest.NewRequest(http.MethodGet, "/api/media-ops/progress?runId=unknown", nil))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusNotFound {
		t.Fatalf("status=%d, want 404", res.StatusCode)
	}
}

func TestMediaOpsIntegrityStartRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest(http.MethodPost, "/api/media-ops/integrity/start", nil)
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("X-Real-IP", "127.0.0.1")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusForbidden {
		t.Fatalf("status=%d, want 403", res.StatusCode)
	}
}

func TestMediaOpsHnimeStartRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest(http.MethodPost, "/api/media-ops/hnime/start", nil)
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("X-Real-IP", "127.0.0.1")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusForbidden {
		t.Fatalf("status=%d, want %d", res.StatusCode, http.StatusForbidden)
	}
}

func TestMediaOpsQueuePause(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	const path = "/api/media-ops/queue/pause"
	for _, tc := range []struct {
		body string
		want int
	}{
		{`{"queue":"qbt-sort"}`, 400},
		{`{"queue":"index-sync","paused":true}`, 400},
		{`{"queue":"integrity-check","paused":true}`, 200},
		{`{"queue":"integrity-check","paused":false}`, 200},
	} {
		resp, err := http.Post(server.URL+path, "application/json", strings.NewReader(tc.body))
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != tc.want {
			t.Fatalf("%s: status %d want %d", tc.body, resp.StatusCode, tc.want)
		}
	}
	req := httptest.NewRequest(http.MethodPost, path, nil)
	req.RemoteAddr = "192.0.2.20:9382"
	res, err := app.Test(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != 403 {
		t.Fatalf("nonlocal request: %d", res.StatusCode)
	}
}

func TestMediaOpsHnimeReplanRouteRequiresRunID(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	request, err := http.NewRequest(http.MethodPost, server.URL+"/api/media-ops/hnime/replan", strings.NewReader(`{}`))
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusBadRequest {
		t.Fatalf("status=%d, want %d", response.StatusCode, http.StatusBadRequest)
	}
}

func TestMediaSortTitleAliasesRouteReadsArchivedClickHouseArtifact(t *testing.T) {
	var query string
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		query = string(body)
		_, _ = io.WriteString(w, `{"content":"alias\tcanonical_title\tactive\nFamily\tFamily, Gajokgyehoek\tyes\n"}`)
	}))
	defer clickhouse.Close()
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MoviesExts: []string{"mkv"}})
	dom.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	res, err := http.Get(server.URL + "/api/media-ops/title-aliases")
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	body, err := io.ReadAll(res.Body)
	if err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusOK || !strings.Contains(string(body), "Gajokgyehoek") {
		t.Fatalf("status=%d body=%s", res.StatusCode, body)
	}
	if !strings.Contains(query, "endsWith(path, '/data/media-sort/asnew_title_alias_manual.tsv')") {
		t.Fatalf("route did not query the exact archived alias artifact: %s", query)
	}
}

func TestMediaOpsProgressDoesNotBlockOnClickHouseSync(t *testing.T) {
	root := t.TempDir()
	scope := filepath.Join(root, "Example S01 [1of_w0]")
	if err := os.MkdirAll(scope, 0o700); err != nil {
		t.Fatal(err)
	}
	video := filepath.Join(scope, "Example S01E01.mkv")
	if err := os.WriteFile(video, []byte("fixture video payload"), 0o600); err != nil {
		t.Fatal(err)
	}
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		if strings.HasPrefix(string(body), "SELECT ancestor,") {
			_, _ = io.WriteString(w, `{"ancestor":"`+root+`","subtreeSize":21,"subtreeFiles":1,"subtreeDirs":1}`)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer clickhouse.Close()

	dbPath := filepath.Join(t.TempDir(), "progress.sqlite")
	ops, err := mediaops.Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	const runID = "run-progress-sync"
	const itemID = "0123456789abcdef0123456789abcdef01234567"
	if err := ops.UpsertPlan(mediaops.Run{ID: runID, Task: "qbt-sort", Status: "completed"}, []mediaops.PlanItem{{
		ID: itemID, Title: "Example S01E01", State: "pending", SourcePath: "/incoming/Example S01E01.mkv",
		DestinationPath: video, DestinationScope: scope,
	}}); err != nil {
		t.Fatal(err)
	}
	if err := ops.RecordMoveScoped(runID, itemID, "/incoming/Example S01E01.mkv", video, scope); err != nil {
		t.Fatal(err)
	}
	if err := ops.Close(); err != nil {
		t.Fatal(err)
	}

	dom := domain.New(conf.Config{MediaOpsDB: dbPath, ClickHouseURL: clickhouse.URL, SortedRoots: []string{root}, MoviesExts: []string{"mkv"}})
	dom.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	res, err := server.Client().Get(server.URL + "/api/media-ops/progress")
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	var progressSnapshot struct {
		PendingIndexSync int    `json:"pendingIndexSync"`
		SyncError        string `json:"syncError"`
	}
	if err := json.NewDecoder(res.Body).Decode(&progressSnapshot); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusOK || progressSnapshot.PendingIndexSync != 1 || progressSnapshot.SyncError != "" {
		t.Fatalf("status=%d snapshot=%+v", res.StatusCode, progressSnapshot)
	}

	syncResponse, err := server.Client().Post(server.URL+"/api/media-ops/sync", "application/json", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer syncResponse.Body.Close()
	if syncResponse.StatusCode != http.StatusAccepted {
		body, _ := io.ReadAll(syncResponse.Body)
		t.Fatalf("sync status=%d body=%s", syncResponse.StatusCode, body)
	}
	deadline := time.Now().Add(2 * time.Second)
	var snapshot mediaops.Snapshot
	for time.Now().Before(deadline) {
		snapshot, err = dom.MediaOpsStatus()
		if err != nil {
			t.Fatal(err)
		}
		if snapshot.PendingSync == 0 {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("ClickHouse sync worker did not drain the receipt: %+v", snapshot)
}

func TestMediaOpsSyncRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest("POST", "/api/media-ops/sync", nil)
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("X-Real-IP", "127.0.0.1")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != 403 {
		t.Fatalf("status=%d, want 403", res.StatusCode)
	}
}

func TestMediaOpsStartRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest("POST", "/api/media-ops/start", nil)
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("X-Real-IP", "127.0.0.1")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != 403 {
		t.Fatalf("status=%d, want 403", res.StatusCode)
	}
}

func TestMediaOpsExternalMoveRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest(http.MethodPost, "/api/media-ops/record-external-move", strings.NewReader(`{"sourcePath":"/library/old","destinationPath":"/library/new","destinationScope":"/library/new"}`))
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("Content-Type", "application/json")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusForbidden {
		t.Fatalf("status=%d, want %d", res.StatusCode, http.StatusForbidden)
	}
}

func TestMediaOpsExternalDeleteRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest(http.MethodPost, "/api/media-ops/record-external-delete", strings.NewReader(`{"sourcePath":"/library/old.mkv"}`))
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("Content-Type", "application/json")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusForbidden {
		t.Fatalf("status=%d, want %d", res.StatusCode, http.StatusForbidden)
	}
}

func TestMediaLibrarySnapshotRouteReturnsIndexedPathsToLoopback(t *testing.T) {
	var query string
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(body)
		_, _ = io.WriteString(w, `{"path":"/library/Indexed Show S01 [2of_w0]","dir":"/library","base":"Indexed Show S01 [2of_w0]","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`)
	}))
	defer clickhouse.Close()
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MoviesExts: []string{"mkv", "mp4"}})
	dom.Store = model.NewStore(conf.Config{
		ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer", ClickHouseUser: "userC", ClickHousePass: "passC",
	}, clickhouse.Client())
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	res, err := server.Client().Post(server.URL+"/api/media-ops/library-snapshot", "application/json", strings.NewReader(`{"roots":["/library"]}`))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	var body struct {
		Entries     []model.LibraryIndexEntry `json:"entries"`
		TitleScoped *bool                     `json:"titleScoped"`
	}
	if err := json.NewDecoder(res.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusOK || len(body.Entries) != 1 || body.Entries[0].Base != "Indexed Show S01 [2of_w0]" {
		t.Fatalf("status=%d entries=%#v", res.StatusCode, body.Entries)
	}
	if body.TitleScoped != nil {
		t.Fatalf("full snapshot unexpectedly returned titleScoped metadata: %v", *body.TitleScoped)
	}
	if !strings.HasPrefix(query, "SELECT path, dir, base, ext, root, rootKind, is_dir, size, toUnixTimestamp64Milli(modified_at) AS modifiedAt FROM entries") {
		t.Fatalf("expected request to use ClickHouse library paths, got %q", query)
	}
}

func TestMediaLibrarySnapshotRouteMarksSelectiveSnapshot(t *testing.T) {
	var query string
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			http.Error(w, "bad request", http.StatusInternalServerError)
			return
		}
		query = string(body)
		_, _ = io.WriteString(w, `{"path":"/library","dir":"/","base":"library","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`)
	}))
	defer clickhouse.Close()
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MoviesExts: []string{"mkv"}})
	dom.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	res, err := server.Client().Post(server.URL+"/api/media-ops/library-snapshot", "application/json", strings.NewReader(`{"roots":["/library"],"titleHints":["Indexed Show"]}`))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	var body struct {
		Entries     []model.LibraryIndexEntry `json:"entries"`
		TitleScoped *bool                     `json:"titleScoped"`
	}
	if err := json.NewDecoder(res.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusOK || body.TitleScoped == nil || !*body.TitleScoped {
		t.Fatalf("status=%d titleScoped=%v entries=%#v", res.StatusCode, body.TitleScoped, body.Entries)
	}
	if !strings.Contains(query, "matchingSubtrees AS (") || strings.Contains(query, "WHERE (is_dir = 1 OR ext IN ('.mkv')) AND (path = '/library' OR startsWith(path, concat('/library', '/')))") {
		t.Fatalf("selective route did not issue a title-scoped query: %s", query)
	}
}

func TestMediaLibrarySnapshotSelectiveFailureDoesNotFallBack(t *testing.T) {
	queries := 0
	clickhouse := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		queries++
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		if !strings.Contains(string(body), "matchingSubtrees AS (") {
			t.Errorf("expected selective query, got %s", body)
		}
		http.Error(w, "selective query unavailable", http.StatusInternalServerError)
	}))
	defer clickhouse.Close()
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite"), MoviesExts: []string{"mkv"}})
	dom.Store = model.NewStore(conf.Config{ClickHouseURL: clickhouse.URL, ClickHouseDB: "indexer"}, clickhouse.Client())
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	res, err := server.Client().Post(server.URL+"/api/media-ops/library-snapshot", "application/json", strings.NewReader(`{"roots":["/library"],"titleHints":["Indexed Show"]}`))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusServiceUnavailable || queries != 1 {
		t.Fatalf("status=%d queries=%d, want 503 after one selective query", res.StatusCode, queries)
	}
}

func TestMediaLibrarySnapshotRouteRejectsNonLoopback(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
	app := (&WebServer{Domain: dom}).App()
	request := httptest.NewRequest(http.MethodPost, "/api/media-ops/library-snapshot", strings.NewReader(`{"roots":["/library"]}`))
	request.RemoteAddr = "192.0.2.10:4567"
	request.Header.Set("Content-Type", "application/json")
	res, err := app.Test(request)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusForbidden {
		t.Fatalf("status=%d, want %d", res.StatusCode, http.StatusForbidden)
	}
}

func TestMediaOpsMountCheckFailsClosedWhenManifestIsMissing(t *testing.T) {
	dom := domain.New(conf.Config{
		MediaOpsDB:                 filepath.Join(t.TempDir(), "progress.sqlite"),
		MediaMountExpectationsPath: filepath.Join(t.TempDir(), "missing-mounts.json"),
	})
	server := httptest.NewServer((&WebServer{Domain: dom}).Handler())
	defer server.Close()
	requestBody := `{"paths":["/media/library/Show S01"],"write":true}`
	res, err := server.Client().Post(server.URL+"/api/media-ops/check-mounts", "application/json", strings.NewReader(requestBody))
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	body, err := io.ReadAll(res.Body)
	if err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusServiceUnavailable || !strings.Contains(string(body), "expectation manifest unavailable") {
		t.Fatalf("status=%d body=%s", res.StatusCode, body)
	}
}

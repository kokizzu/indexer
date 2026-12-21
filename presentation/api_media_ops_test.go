package presentation

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"indexer/conf"
	"indexer/domain"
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
		Entries []model.LibraryIndexEntry `json:"entries"`
	}
	if err := json.NewDecoder(res.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != http.StatusOK || len(body.Entries) != 1 || body.Entries[0].Base != "Indexed Show S01 [2of_w0]" {
		t.Fatalf("status=%d entries=%#v", res.StatusCode, body.Entries)
	}
	if !strings.HasPrefix(query, "SELECT path, dir, base, ext, root, rootKind, is_dir, size, toUnixTimestamp64Milli(modified_at) AS modifiedAt FROM entries") {
		t.Fatalf("expected request to use ClickHouse library paths, got %q", query)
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

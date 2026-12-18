package presentation

import (
	"io"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"indexer/conf"
	"indexer/domain"
)

func TestMediaOpsProgressRouteReturnsEmptySnapshot(t *testing.T) {
	dom := domain.New(conf.Config{MediaOpsDB: filepath.Join(t.TempDir(), "progress.sqlite")})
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

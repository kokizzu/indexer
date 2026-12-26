package presentation

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"indexer/conf"
	"indexer/domain"
)

func TestResolvePasswordUsesConfiguredPasswordWithoutPrompt(t *testing.T) {
	t.Setenv("INDEXER_PASSWORD", "")
	cli := &CLI{
		Domain: domain.New(conf.Config{Password: "configured-secret"}),
		Stderr: io.Discard,
		Stdin:  strings.NewReader(""),
	}

	password, rest, err := cli.resolvePassword([]string{"argument"})
	if err != nil {
		t.Fatalf("resolvePassword() error = %v", err)
	}
	if password != "configured-secret" {
		t.Fatalf("resolvePassword() = %q, want configured password", password)
	}
	if len(rest) != 1 || rest[0] != "argument" {
		t.Fatalf("remaining args = %#v, want [argument]", rest)
	}
}

func TestRunManageRemoteQueueUsesConfiguredPassword(t *testing.T) {
	t.Setenv("MEDIA_OPS_MANAGE_ACTION", "move")
	t.Setenv("MEDIA_OPS_MANAGE_SOURCE", "/media/source/Season [8Ew0]")
	t.Setenv("MEDIA_OPS_MANAGE_DESTINATION", "/media/target")
	t.Setenv("MEDIA_OPS_MANAGE_NEW_PATH", "")
	var received domain.ManageQueueIn
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/api/manage/queue" {
			t.Errorf("request = %s %s, want POST /api/manage/queue", r.Method, r.URL.Path)
		}
		if err := json.NewDecoder(r.Body).Decode(&received); err != nil {
			t.Errorf("decode request: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true,"message":"queued move task-1"}`)
	}))
	defer server.Close()
	t.Setenv("MEDIA_OPS_URL", server.URL)

	var stdout, stderr bytes.Buffer
	cli := &CLI{
		Domain: &domain.Domain{Cfg: conf.Config{Password: "configured-secret"}},
		Stdout: &stdout,
		Stderr: &stderr,
	}
	if code := cli.runManageRemoteQueue(); code != 0 {
		t.Fatalf("runManageRemoteQueue() = %d, stderr = %q", code, stderr.String())
	}
	if received.Action != "move" || received.SrcPath != "/media/source/Season [8Ew0]" || received.DstDir != "/media/target" {
		t.Fatalf("request fields = %#v", received)
	}
	if received.Password != "configured-secret" {
		t.Fatalf("request did not use configured password")
	}
	if strings.Contains(stdout.String(), "configured-secret") || strings.Contains(stderr.String(), "configured-secret") {
		t.Fatal("password was printed")
	}
}

func TestRunManageRemoteQueueQueuesDelete(t *testing.T) {
	t.Setenv("MEDIA_OPS_MANAGE_ACTION", "delete")
	t.Setenv("MEDIA_OPS_MANAGE_SOURCE", "/media/library/duplicate-season")
	t.Setenv("MEDIA_OPS_MANAGE_DESTINATION", "")
	t.Setenv("MEDIA_OPS_MANAGE_NEW_PATH", "")
	var received domain.ManageQueueIn
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/api/manage/queue" {
			t.Errorf("request = %s %s, want POST /api/manage/queue", r.Method, r.URL.Path)
		}
		if err := json.NewDecoder(r.Body).Decode(&received); err != nil {
			t.Errorf("decode request: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true,"message":"queued delete task-1"}`)
	}))
	defer server.Close()
	t.Setenv("MEDIA_OPS_URL", server.URL)

	var stdout, stderr bytes.Buffer
	cli := &CLI{
		Domain: &domain.Domain{Cfg: conf.Config{Password: "configured-secret"}},
		Stdout: &stdout,
		Stderr: &stderr,
	}
	if code := cli.runManageRemoteQueue(); code != 0 {
		t.Fatalf("runManageRemoteQueue() = %d, stderr = %q", code, stderr.String())
	}
	if received.Action != "delete" || received.SrcPath != "/media/library/duplicate-season" {
		t.Fatalf("request fields = %#v", received)
	}
	if received.Password != "configured-secret" {
		t.Fatal("request did not use configured password")
	}
	if strings.Contains(stdout.String(), "configured-secret") || strings.Contains(stderr.String(), "configured-secret") {
		t.Fatal("password was printed")
	}
}

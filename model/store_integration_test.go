//go:build integration

package model

import (
	"fmt"
	"net/http"
	"path/filepath"
	"testing"
	"time"

	"github.com/ory/dockertest/v3"

	"indexer/conf"
)

func TestStoreIntegrationWithClickHouse(t *testing.T) {
	pool, err := dockertest.NewPool("")
	if err != nil {
		t.Skipf("docker unavailable: %v", err)
	}
	resource, err := pool.Run("clickhouse/clickhouse-server", "22.8", []string{})
	if err != nil {
		t.Skipf("cannot start clickhouse docker: %v", err)
	}
	t.Cleanup(func() {
		_ = pool.Purge(resource)
	})

	cfg := conf.Config{
		ClickHouseURL:  "http://127.0.0.1:" + resource.GetPort("8123/tcp"),
		ClickHouseDB:   fmt.Sprintf("indexer_test_%d", time.Now().UnixNano()),
		ClickHouseUser: "default",
		ClickHousePass: "",
	}
	store := NewStore(cfg, &http.Client{Timeout: 30 * time.Second})
	if err := pool.Retry(func() error {
		return store.ExecRaw("SELECT 1", "")
	}); err != nil {
		t.Fatalf("clickhouse not ready: %v", err)
	}
	if err := store.ExecRaw("CREATE DATABASE IF NOT EXISTS "+quoteIdent(cfg.ClickHouseDB), ""); err != nil {
		t.Fatal(err)
	}
	if err := store.ApplyMigrations(filepath.Join("..", "migrations")); err != nil {
		t.Fatal(err)
	}

	ts := time.Date(2026, 5, 20, 12, 34, 56, 789000000, time.UTC)
	entries := []FileEntry{
		{
			Path:        "/library/_ws/Scream 3 [w0]",
			Dir:         "/library/_ws",
			Base:        "Scream 3 [w0]",
			Ext:         "",
			Root:        "/library/_ws",
			RootKind:    "sorted",
			IsDir:       1,
			Size:        0,
			ModifiedAt:  ts,
			Fingerprint: "",
			Content:     "scream 3 w0",
		},
		{
			Path:        "/library/_ws/Scream 3 [w0]/movie.mkv",
			Dir:         "/library/_ws/Scream 3 [w0]",
			Base:        "movie.mkv",
			Ext:         ".mkv",
			Root:        "/library/_ws",
			RootKind:    "sorted",
			IsDir:       0,
			Size:        12345,
			ModifiedAt:  ts,
			Fingerprint: "dup-fp",
			Content:     "movie mkv",
		},
		{
			Path:        "/library/_ws/Scream 3 [w0]/movie-copy.mkv",
			Dir:         "/library/_ws/Scream 3 [w0]",
			Base:        "movie-copy.mkv",
			Ext:         ".mkv",
			Root:        "/library/_ws",
			RootKind:    "sorted",
			IsDir:       0,
			Size:        12345,
			ModifiedAt:  ts,
			Fingerprint: "dup-fp",
			Content:     "movie copy mkv",
		},
	}
	if err := store.ReplaceEntries(entries); err != nil {
		t.Fatal(err)
	}

	gotEntries, err := store.LoadEntries()
	if err != nil {
		t.Fatal(err)
	}
	if len(gotEntries) != 3 {
		t.Fatalf("expected 3 entries, got %d", len(gotEntries))
	}
	if gotEntries[1].ModifiedAt.UTC().Format(clickHouseTimeLayout) != "2026-05-20 12:34:56.789" {
		t.Fatalf("unexpected modified_at roundtrip: %s", gotEntries[1].ModifiedAt.UTC().Format(clickHouseTimeLayout))
	}

	results, err := store.Search("scream", "dir", 10)
	if err != nil {
		t.Fatal(err)
	}
	if len(results) == 0 {
		t.Fatal("expected directory search result")
	}

	dups, err := store.Duplicates()
	if err != nil {
		t.Fatal(err)
	}
	if len(dups) == 0 || len(dups[0].Paths) < 2 {
		t.Fatalf("expected duplicate group, got %#v", dups)
	}

	if err := store.RefreshDirectoryStats([]string{entries[1].Path}); err != nil {
		t.Fatal(err)
	}
	const renamed = "/library/_ws/Renamed"
	if err := store.RenameEntries(entries[0].Path, renamed); err != nil {
		t.Fatal(err)
	}
	moved, err := store.LoadEntriesUnder(renamed)
	if err != nil {
		t.Fatal(err)
	}
	if len(moved) != 3 || moved[0].Path != renamed || moved[0].SubtreeFiles != 2 ||
		moved[0].SubtreeSize != entries[1].Size+entries[2].Size {
		t.Fatalf("renamed directory lost its totals: %+v", moved)
	}
	// A staged directory can have an inode size but no prior subtree totals.
	for name, refresh := range map[string]func(string) error{
		"move":   func(dst string) error { return store.RefreshMoveStats(entries[0].Path, dst) },
		"rename": store.RefreshRenamedDirectory,
	} {
		if err := store.Exec("ALTER TABLE entries UPDATE subtree_size = 0, subtree_files = 0 WHERE is_dir = 1 SETTINGS mutations_sync=2"); err != nil {
			t.Fatal(err)
		}
		if err := refresh(renamed); err != nil {
			t.Fatal(err)
		}
		refreshed, err := store.LoadEntriesUnder(renamed)
		if err != nil {
			t.Fatal(err)
		}
		if len(refreshed) != 3 || refreshed[0].SubtreeFiles != 2 || refreshed[0].SubtreeSize != moved[0].SubtreeSize {
			t.Fatalf("%s retained stale totals: %+v", name, refreshed)
		}
	}

	historyEntry := ManageHistoryEntry{
		ID:              "hist-1",
		Action:          "categorize",
		Status:          "done",
		SrcPath:         "/library/_us/Show Name S01 [12Ew0]",
		DstPath:         "",
		DstDir:          "/library/_ws/_w",
		VideosOnly:      true,
		WatchedCount:    3,
		RemoveEmptyDirs: true,
		Message:         "categorize completed moved=12 skipped_existing=1 removed_empty_dirs=4",
		CreatedAt:       "2026-05-20 12:34:56.789",
		StartedAt:       "2026-05-20 12:35:00.000",
		FinishedAt:      "2026-05-20 12:35:10.000",
	}
	if err := store.InsertManageHistory(historyEntry); err != nil {
		t.Fatal(err)
	}
	historyRows, err := store.ListManageHistory(10)
	if err != nil {
		t.Fatal(err)
	}
	if len(historyRows) == 0 {
		t.Fatal("expected manage history rows")
	}
	gotHistory, err := store.GetManageHistory(historyEntry.ID)
	if err != nil {
		t.Fatal(err)
	}
	if gotHistory.Action != historyEntry.Action ||
		gotHistory.SrcPath != historyEntry.SrcPath ||
		gotHistory.DstDir != historyEntry.DstDir ||
		gotHistory.VideosOnly != historyEntry.VideosOnly ||
		gotHistory.WatchedCount != historyEntry.WatchedCount ||
		gotHistory.RemoveEmptyDirs != historyEntry.RemoveEmptyDirs {
		t.Fatalf("unexpected manage history roundtrip: got=%+v want=%+v", gotHistory, historyEntry)
	}
}

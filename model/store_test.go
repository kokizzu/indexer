package model

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
	"time"

	"indexer/conf"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (r roundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return r(req)
}

func TestInsertSendsQueryAndJSONEachRowBody(t *testing.T) {
	var gotURL string
	var gotBody string
	client := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			raw, err := io.ReadAll(req.Body)
			if err != nil {
				t.Fatal(err)
			}
			gotURL = req.URL.String()
			gotBody = string(raw)
			return &http.Response{
				StatusCode: http.StatusOK,
				Status:     "200 OK",
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(nil)),
				Request:    req,
			}, nil
		}),
	}
	store := NewStore(conf.Config{
		ClickHouseURL:  "http://127.0.0.1:8127",
		ClickHouseDB:   "indexer",
		ClickHouseUser: "userC",
		ClickHousePass: "passC",
	}, client)
	body := "{\"path\":\"/tmp/a\"}\n"
	if err := store.Insert("INSERT INTO entries FORMAT JSONEachRow", body); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(gotURL, "database=indexer") {
		t.Fatalf("expected database in URL, got %q", gotURL)
	}
	if !strings.HasPrefix(gotBody, "INSERT INTO entries FORMAT JSONEachRow\n") {
		t.Fatalf("expected insert query prefix, got %q", gotBody)
	}
	if !strings.Contains(gotBody, body) {
		t.Fatalf("expected json body after query, got %q", gotBody)
	}
}

func TestExecAndQuerySendSQLInRequestBody(t *testing.T) {
	var seen []string
	client := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			raw, err := io.ReadAll(req.Body)
			if err != nil {
				t.Fatal(err)
			}
			seen = append(seen, string(raw))
			respBody := []byte{}
			if strings.Contains(string(raw), "SELECT version FROM schema_migrations") {
				respBody = []byte("{\"version\":\"001_entries.sql\"}\n")
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Status:     "200 OK",
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(respBody)),
				Request:    req,
			}, nil
		}),
	}
	store := NewStore(conf.Config{
		ClickHouseURL:  "http://127.0.0.1:8127",
		ClickHouseDB:   "indexer",
		ClickHouseUser: "userC",
		ClickHousePass: "passC",
	}, client)
	if err := store.Exec("TRUNCATE TABLE entries"); err != nil {
		t.Fatal(err)
	}
	rows, err := store.Query("SELECT version FROM schema_migrations FORMAT JSONEachRow")
	if err != nil {
		t.Fatal(err)
	}
	if len(rows) != 1 || rows[0]["version"] != "001_entries.sql" {
		t.Fatalf("unexpected query rows: %#v", rows)
	}
	if len(seen) < 2 {
		t.Fatalf("expected exec and query requests, got %d", len(seen))
	}
	if seen[0] != "TRUNCATE TABLE entries" {
		t.Fatalf("unexpected exec payload: %q", seen[0])
	}
	if seen[1] != "SELECT version FROM schema_migrations FORMAT JSONEachRow" {
		t.Fatalf("unexpected query payload: %q", seen[1])
	}
}

func TestMarshalEntryForClickHouseUsesClickHouseTimeFormat(t *testing.T) {
	entry := FileEntry{
		Path:        "/tmp/a",
		Dir:         "/tmp",
		Base:        "a",
		Ext:         ".mkv",
		Root:        "/tmp",
		RootKind:    "unsorted",
		IsDir:       0,
		Size:        123,
		ModifiedAt:  time.Date(2026, 5, 20, 12, 34, 56, 789000000, time.UTC),
		Fingerprint: "fp",
		Content:     "a mkv",
	}
	raw, err := marshalEntryForClickHouse(entry)
	if err != nil {
		t.Fatal(err)
	}
	var row map[string]any
	if err := json.Unmarshal(raw, &row); err != nil {
		t.Fatal(err)
	}
	if got := row["modified_at"]; got != "2026-05-20 12:34:56.789" {
		t.Fatalf("unexpected modified_at: %#v", got)
	}
}

func TestLibrarySnapshotQueriesOnlyRequestedRootsAndMediaEntries(t *testing.T) {
	var query string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(raw)
		body := `{"path":"/library/Show S01 [2of_w0]","dir":"/library","base":"Show S01 [2of_w0]","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}` + "\n" +
			`{"path":"/library/Show S01 [2of_w0]/Show S01E01.mkv","dir":"/library/Show S01 [2of_w0]","base":"Show S01E01.mkv","ext":".mkv","root":"/library","rootKind":"sorted","is_dir":0,"size":10,"modifiedAt":1787229296789}`
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer", ClickHouseUser: "userC", ClickHousePass: "passC"}, client)
	entries, err := store.LibrarySnapshot([]string{"/library", "/staging"}, []string{"mkv", ".mp4", "MKV"})
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 2 || entries[0].Path != "/library/Show S01 [2of_w0]" || entries[1].Base != "Show S01E01.mkv" {
		t.Fatalf("unexpected indexed library entries: %#v", entries)
	}
	if entries[0].ModifiedAt != 1787229296789 {
		t.Fatalf("unexpected indexed modification time: %+v", entries[0])
	}
	for _, expected := range []string{"path = '/library'", "startsWith(path, concat('/library', '/'))", "path = '/staging'", "startsWith(path, concat('/staging', '/'))", "is_dir = 1", "ext IN ('.mkv', '.mp4')"} {
		if !strings.Contains(query, expected) {
			t.Fatalf("snapshot query missing %q: %s", expected, query)
		}
	}
	if strings.Contains(query, "SELECT *") || strings.Contains(query, "FORMAT JSONEachRow") == false {
		t.Fatalf("expected a narrow JSONEachRow query, got %q", query)
	}
}

func TestNormalizeLibraryTitleHintsKeepsSafeDeduplicatedASCIIKeys(t *testing.T) {
	got := NormalizeLibraryTitleHints([]string{
		"Indexed Show",
		"indexed-show",
		"tiny",
		"Show'); DROP TABLE entries;--",
		"日本語",
	})
	want := []string{"indexedshow", "showdroptableentries"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("normalized title hints=%v, want %v", got, want)
	}
}

func TestLibrarySnapshotByTitleHintsReturnsMatchingTopLevelSubtree(t *testing.T) {
	var query string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(raw)
		body := strings.Join([]string{
			`{"path":"/library","dir":"/","base":"library","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`,
			`{"path":"/library/Indexed Show S02 [2of_w0]","dir":"/library","base":"Indexed Show S02 [2of_w0]","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`,
			`{"path":"/library/Indexed Show S02 [2of_w0]/S02","dir":"/library/Indexed Show S02 [2of_w0]","base":"S02","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`,
			`{"path":"/library/Indexed Show S02 [2of_w0]/S02/Indexed.Show.S02E01.mkv","dir":"/library/Indexed Show S02 [2of_w0]/S02","base":"Indexed.Show.S02E01.mkv","ext":".mkv","root":"/library","rootKind":"sorted","is_dir":0,"size":10,"modifiedAt":1787229296789}`,
			`{"path":"/library/Indexed Show S02 [2of_w0]/S02/Indexed.Show.S02E02.mkv","dir":"/library/Indexed Show S02 [2of_w0]/S02","base":"Indexed.Show.S02E02.mkv","ext":".mkv","root":"/library","rootKind":"sorted","is_dir":0,"size":10,"modifiedAt":1787229296789}`,
		}, "\n")
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	entries, err := store.LibrarySnapshotByTitleHints([]string{"/library"}, []string{"mkv"}, []string{"Indexed Show S02"})
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 5 || entries[0].Path != "/library" || entries[1].Path != "/library/Indexed Show S02 [2of_w0]" || entries[2].Base != "S02" || entries[4].Base != "Indexed.Show.S02E02.mkv" {
		t.Fatalf("unexpected selective snapshot: %#v", entries)
	}
	for _, expected := range []string{
		"matchingSubtrees AS (",
		"arrayFirst(requestedRoot -> startsWith(path, concat(requestedRoot, '/')), requestedRoots)",
		"startsWith(path, concat('/library', '/'))",
		"replaceRegexpAll(lowerUTF8(base), '[^a-z0-9]', '')",
		"position(replaceRegexpAll(lowerUTF8(base), '[^a-z0-9]', ''), titleHint) > 0",
		"arrayExists(topLevel -> path = topLevel OR startsWith(path, concat(topLevel, '/'))",
		"'indexedshows02'",
	} {
		if !strings.Contains(query, expected) {
			t.Fatalf("selective query missing %q: %s", expected, query)
		}
	}
	if strings.Contains(query, "WHERE (is_dir = 1 OR ext IN ('.mkv')) AND (path = '/library' OR startsWith(path, concat('/library', '/')))") {
		t.Fatalf("selective query selected all root descendants: %s", query)
	}
}

func TestLibrarySnapshotByTitleHintsNoMatchIsRootOnly(t *testing.T) {
	var query string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(raw)
		body := `{"path":"/library","dir":"/","base":"library","ext":"","root":"/library","rootKind":"sorted","is_dir":1,"size":0,"modifiedAt":1787229296789}`
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	entries, err := store.LibrarySnapshotByTitleHints([]string{"/library"}, []string{"mkv"}, []string{"not-in-library"})
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Path != "/library" {
		t.Fatalf("no-match snapshot=%#v, want root row only", entries)
	}
	if !strings.Contains(query, "matchingSubtrees AS (") || !strings.Contains(query, "'notinlibrary'") {
		t.Fatalf("expected selective no-match query, got %s", query)
	}
	if strings.Contains(query, "FROM entries WHERE (is_dir = 1 OR ext IN ('.mkv')) AND (path = '/library' OR startsWith(path, concat('/library', '/')))") {
		t.Fatalf("no-match query fell back to full-root descendants: %s", query)
	}
}

func TestLibrarySnapshotByTitleHintsWithNoUsableKeyQueriesOnlyRoots(t *testing.T) {
	var query string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(raw)
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader("")), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	entries, err := store.LibrarySnapshotByTitleHints([]string{"/library"}, []string{"mkv"}, []string{"tiny", "日本語"})
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 0 {
		t.Fatalf("unexpected root-only entries: %#v", entries)
	}
	if !strings.Contains(query, "WHERE path IN ('/library')") || strings.Contains(query, "startsWith(path") {
		t.Fatalf("invalid hints did not produce a root-only query: %s", query)
	}
}

func TestLibrarySnapshotByTitleHintsUsesOneBoundedQuery(t *testing.T) {
	var queries []string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		queries = append(queries, string(raw))
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader("")), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	hints := make([]string, 130)
	for i := range hints {
		hints[i] = fmt.Sprintf("titlehint%03d", i)
	}
	if _, err := store.LibrarySnapshotByTitleHints([]string{"/library"}, []string{"mkv"}, hints); err != nil {
		t.Fatal(err)
	}
	if len(queries) != 1 {
		t.Fatalf("queries=%d, want one bounded query for 130 hints", len(queries))
	}
	count := 0
	for _, hint := range hints {
		if strings.Contains(queries[0], quoteSQL(hint)) {
			count++
		}
	}
	if count != len(hints) || count > LibrarySnapshotTitleHintBatchSize {
		t.Fatalf("query contains %d hints, want all %d within limit %d", count, len(hints), LibrarySnapshotTitleHintBatchSize)
	}
}

func TestMediaTextArtifactBySuffixLoadsOnlyRequestedCompressedArtifact(t *testing.T) {
	var query string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(raw)
		body := `{"content":"alias\tcanonical_title\tactive\nFamily\tFamily, Gajokgyehoek\tyes\n"}`
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	content, err := store.MediaTextArtifactBySuffix("/data/media-sort/asnew_title_alias_manual.tsv")
	if err != nil || !strings.Contains(content, "Family, Gajokgyehoek") {
		t.Fatalf("content=%q err=%v", content, err)
	}
	for _, expected := range []string{
		"FROM media_text_artifacts FINAL", "endsWith(path, '/data/media-sort/asnew_title_alias_manual.tsv')",
		"ORDER BY archive_version DESC LIMIT 1", "FORMAT JSONEachRow",
	} {
		if !strings.Contains(query, expected) {
			t.Fatalf("artifact query missing %q: %s", expected, query)
		}
	}
}

func TestLoadEntriesUnderUsesPathScopedQuery(t *testing.T) {
	var query string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query = string(raw)
		body := `{"path":"/library/Show/e01.mkv","dir":"/library/Show","base":"e01.mkv","ext":".mkv","root":"/library","rootKind":"sorted","is_dir":0,"size":10,"modifiedAt":"2026-05-20 12:34:56.789","fingerprint":"cached","content":"show e01 mkv"}`
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	entries, err := store.LoadEntriesUnder("/library/Show")
	if err != nil || len(entries) != 1 || entries[0].Fingerprint != "cached" {
		t.Fatalf("entries=%+v err=%v", entries, err)
	}
	if !strings.Contains(query, "WHERE path = '/library/Show' OR startsWith(path, concat('/library/Show', '/'))") || strings.Contains(query, "SELECT *") {
		t.Fatalf("expected subtree-scoped query, got %q", query)
	}
	entries, err = store.LoadExactEntries([]string{"/library/Show", "/library/Show/e01.mkv"})
	if err != nil || len(entries) != 1 || !strings.Contains(query, "WHERE path IN ('/library/Show', '/library/Show/e01.mkv')") || strings.Contains(query, "startsWith") {
		t.Fatalf("expected exact selected rows only, got %q: %v", query, err)
	}
	if _, err := store.LoadExactEntries([]string{"/library/../other"}); err == nil {
		t.Fatal("accepted traversal")
	}
}

func TestReplaceSubtreeDeletesOnlyScopeThenInsertsRefreshedEntries(t *testing.T) {
	var seen []string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		seen = append(seen, string(raw))
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader("")), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	entry := FileEntry{Path: "/library/Show/e01.mkv", Dir: "/library/Show", Base: "e01.mkv", Ext: ".mkv", Root: "/library", RootKind: "sorted", Size: 10, Fingerprint: "fp", Content: "show e01 mkv"}
	if err := store.ReplaceSubtree("/library/Show", []FileEntry{entry}); err != nil {
		t.Fatal(err)
	}
	if len(seen) != 2 {
		t.Fatalf("expected scoped delete and one insert, got %d requests: %#v", len(seen), seen)
	}
	if !strings.Contains(seen[0], "ALTER TABLE entries DELETE WHERE path = '/library/Show' OR startsWith(path, concat('/library/Show', '/'))") {
		t.Fatalf("subtree replacement delete was not scoped: %s", seen[0])
	}
	if !strings.Contains(seen[1], "INSERT INTO entries FORMAT JSONEachRow") || !strings.Contains(seen[1], `"path":"/library/Show/e01.mkv"`) {
		t.Fatalf("refreshed entries not inserted: %s", seen[1])
	}
}

func TestRefreshDirectoryStatsAggregatesOnlyChangedAncestorPaths(t *testing.T) {
	var seen []string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		query := string(raw)
		seen = append(seen, query)
		body := ""
		if strings.HasPrefix(query, "SELECT ancestor,") {
			body = `{"ancestor":"/library","subtreeSize":12,"subtreeFiles":2,"subtreeDirs":1}`
		}
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body)), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer"}, client)
	if err := store.RefreshDirectoryStats([]string{"/library/Show/S01/e01.mkv", "/library/Show/S01"}); err != nil {
		t.Fatal(err)
	}
	if len(seen) != 2 || !strings.Contains(seen[0], "ARRAY JOIN ['/library', '/library/Show', '/library/Show/S01'] AS ancestor") {
		t.Fatalf("ancestor aggregate query was not deduplicated/scoped: %#v", seen)
	}
	for _, expected := range []string{"ALTER TABLE entries UPDATE subtree_size = multiIf", "subtree_files = multiIf", "subtree_dirs = multiIf", "WHERE is_dir = 1 AND path IN ('/library')", "SETTINGS mutations_sync=2"} {
		if !strings.Contains(seen[1], expected) {
			t.Fatalf("ancestor stats mutation missing %q: %s", expected, seen[1])
		}
	}
}

func TestRenameEntriesManyUsesScopedClickHouseMutation(t *testing.T) {
	var seen []string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		seen = append(seen, string(raw))
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader("")), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer", ClickHouseUser: "userC", ClickHousePass: "passC"}, client)
	if err := store.RenameEntriesMany([]PathMove{{SourcePath: "/incoming/Show", DestinationPath: "/library/Show"}}); err != nil {
		t.Fatal(err)
	}
	if len(seen) != 2 {
		t.Fatalf("expected an insert followed by a scoped delete, got %d requests: %#v", len(seen), seen)
	}
	for _, expected := range []string{
		"INSERT INTO entries (path, dir, base, ext, root, rootKind, is_dir, size, subtree_size, subtree_files, subtree_dirs, modified_at, fingerprint, content)",
		"SELECT multiIf",
		", is_dir, size, subtree_size, subtree_files, subtree_dirs, modified_at, fingerprint, ",
		"startsWith(path, concat('/incoming/Show', '/'))",
		"FROM entries",
	} {
		if !strings.Contains(seen[0], expected) {
			t.Fatalf("renamed subtree insert missing %q: %s", expected, seen[0])
		}
	}
	for _, expected := range []string{"ALTER TABLE entries DELETE WHERE path = '/incoming/Show'", "startsWith(path, concat('/incoming/Show', '/'))", "SETTINGS mutations_sync=2"} {
		if !strings.Contains(seen[1], expected) {
			t.Fatalf("old subtree delete missing %q: %s", expected, seen[1])
		}
	}
	for _, query := range seen {
		if strings.Contains(query, "ALTER TABLE entries UPDATE path") || strings.Contains(query, "TRUNCATE") {
			t.Fatalf("rename must not update an ordering key or replace the full index: %s", query)
		}
	}
}

func TestRemoveEntriesUsesScopedClickHouseMutation(t *testing.T) {
	var seen []string
	client := &http.Client{Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
		raw, err := io.ReadAll(req.Body)
		if err != nil {
			t.Fatal(err)
		}
		seen = append(seen, string(raw))
		return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: io.NopCloser(strings.NewReader("")), Request: req}, nil
	})}
	store := NewStore(conf.Config{ClickHouseURL: "http://127.0.0.1:8127", ClickHouseDB: "indexer", ClickHouseUser: "userC", ClickHousePass: "passC"}, client)
	if err := store.RemoveEntries([]string{"/library/Show"}); err != nil {
		t.Fatal(err)
	}
	if len(seen) != 1 {
		t.Fatalf("expected one scoped delete request, got %d", len(seen))
	}
	for _, expected := range []string{"ALTER TABLE entries DELETE WHERE", "path = '/library/Show'", "startsWith(path, concat('/library/Show', '/'))", "SETTINGS mutations_sync=2"} {
		if !strings.Contains(seen[0], expected) {
			t.Fatalf("delete mutation missing %q: %s", expected, seen[0])
		}
	}
	if strings.Contains(seen[0], "SELECT") || strings.Contains(seen[0], "TRUNCATE") {
		t.Fatalf("delete must not load or replace the full index: %s", seen[0])
	}
}

func TestSearchPageOrdersByBasenameRelevanceBeforeModifiedTime(t *testing.T) {
	var seen []string
	client := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			raw, err := io.ReadAll(req.Body)
			if err != nil {
				t.Fatal(err)
			}
			sql := string(raw)
			seen = append(seen, sql)
			respBody := []byte("{\"total\":0}\n")
			if strings.Contains(sql, "SELECT path, base, root, rootKind") {
				respBody = nil
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Status:     "200 OK",
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(respBody)),
				Request:    req,
			}, nil
		}),
	}
	store := NewStore(conf.Config{
		ClickHouseURL:  "http://127.0.0.1:8127",
		ClickHouseDB:   "indexer",
		ClickHouseUser: "userC",
		ClickHousePass: "passC",
	}, client)
	if _, err := store.SearchPage("zaka", "dir", 100, 0); err != nil {
		t.Fatal(err)
	}
	if len(seen) < 2 {
		t.Fatalf("expected count and data queries, got %d", len(seen))
	}
	query := seen[1]
	if !strings.Contains(query, "positionCaseInsensitiveUTF8(lowerUTF8(base), 'zaka')") {
		t.Fatalf("expected basename relevance in query, got %q", query)
	}
	if !strings.Contains(query, "ORDER BY") || !strings.Contains(query, "modified_at DESC") {
		t.Fatalf("expected ordered search query, got %q", query)
	}
}

func TestSearchPageRepeatedTokensRequireRepeatedMatches(t *testing.T) {
	var seen []string
	client := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			raw, err := io.ReadAll(req.Body)
			if err != nil {
				t.Fatal(err)
			}
			sql := string(raw)
			seen = append(seen, sql)
			respBody := []byte("{\"total\":0}\n")
			if strings.Contains(sql, "SELECT path, base, root, rootKind") {
				respBody = nil
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Status:     "200 OK",
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(respBody)),
				Request:    req,
			}, nil
		}),
	}
	store := NewStore(conf.Config{
		ClickHouseURL:  "http://127.0.0.1:8127",
		ClickHouseDB:   "indexer",
		ClickHouseUser: "userC",
		ClickHousePass: "passC",
	}, client)
	if _, err := store.SearchPage("cha cha cha", "all", 100, 0); err != nil {
		t.Fatal(err)
	}
	if len(seen) < 2 {
		t.Fatalf("expected count and data queries, got %d", len(seen))
	}
	query := seen[1]
	if !strings.Contains(query, "countSubstrings(lowerUTF8(content), 'cha') >= 3") {
		t.Fatalf("expected repeated-token count in query, got %q", query)
	}
	if strings.Contains(query, "hasTokenCaseInsensitive(content, 'cha') OR positionCaseInsensitiveUTF8(lowerUTF8(content), 'cha') > 0") {
		t.Fatalf("expected repeated-token query not to use single-token clause, got %q", query)
	}
	if !strings.Contains(query, "is_dir = 0 AND countSubstrings(lowerUTF8(base), 'cha') >= 3") {
		t.Fatalf("expected file repeated-token count to use base, got %q", query)
	}
	if !strings.Contains(query, "is_dir = 1 AND countSubstrings(lowerUTF8(content), 'cha') >= 3") {
		t.Fatalf("expected dir repeated-token count to use content, got %q", query)
	}
}

func TestSearchPageRepeatedTokensForFileKindUseBasename(t *testing.T) {
	var seen []string
	client := &http.Client{
		Transport: roundTripFunc(func(req *http.Request) (*http.Response, error) {
			raw, err := io.ReadAll(req.Body)
			if err != nil {
				t.Fatal(err)
			}
			sql := string(raw)
			seen = append(seen, sql)
			respBody := []byte("{\"total\":0}\n")
			if strings.Contains(sql, "SELECT path, base, root, rootKind") {
				respBody = nil
			}
			return &http.Response{
				StatusCode: http.StatusOK,
				Status:     "200 OK",
				Header:     make(http.Header),
				Body:       io.NopCloser(bytes.NewReader(respBody)),
				Request:    req,
			}, nil
		}),
	}
	store := NewStore(conf.Config{
		ClickHouseURL:  "http://127.0.0.1:8127",
		ClickHouseDB:   "indexer",
		ClickHouseUser: "userC",
		ClickHousePass: "passC",
	}, client)
	if _, err := store.SearchPage("cha cha cha", "file", 100, 0); err != nil {
		t.Fatal(err)
	}
	if len(seen) < 2 {
		t.Fatalf("expected count and data queries, got %d", len(seen))
	}
	query := seen[1]
	if !strings.Contains(query, "countSubstrings(lowerUTF8(base), 'cha') >= 3") {
		t.Fatalf("expected repeated-token file query to use basename, got %q", query)
	}
	if strings.Contains(query, "countSubstrings(lowerUTF8(content), 'cha') >= 3") {
		t.Fatalf("expected file query not to use content for repeated tokens, got %q", query)
	}
}

func TestSearchWhereUsesCompactMatchingForPunctuationInTitles(t *testing.T) {
	where := searchWhere("Don't Hurt Me, My Healer", "dir")
	if len(where) != 2 || where[1] != "is_dir = 1" {
		t.Fatalf("search where clauses = %#v, want compact clause and directory filter", where)
	}
	if !strings.Contains(where[0], "'donthurtmemyhealer'") {
		t.Fatalf("compact search needle missing from query: %q", where[0])
	}
	if strings.Contains(where[0], "hasTokenCaseInsensitive") {
		t.Fatalf("punctuated title should not be sent to token matcher: %q", where[0])
	}
}

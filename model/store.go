package model

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"github.com/kokizzu/gotro/X"
	"indexer/conf"
)

type Store struct {
	cfg    conf.Config
	client *http.Client
}

const clickHouseTimeLayout = "2006-01-02 15:04:05.999"

func NewStore(cfg conf.Config, client *http.Client) *Store {
	return &Store{cfg: cfg, client: client}
}

func (s *Store) EnsureSchema() error {
	if err := s.ExecRaw("CREATE DATABASE IF NOT EXISTS "+quoteIdent(s.cfg.ClickHouseDB), ""); err != nil {
		return err
	}
	return s.ApplyMigrations("migrations")
}

func (s *Store) ApplyMigrations(dir string) error {
	if err := s.Exec(`CREATE TABLE IF NOT EXISTS schema_migrations (
  version String,
  applied_at DateTime DEFAULT now()
) ENGINE = MergeTree
ORDER BY version`); err != nil {
		return err
	}

	appliedRows, err := s.Query("SELECT version FROM schema_migrations FORMAT JSONEachRow")
	if err != nil {
		return err
	}
	applied := map[string]struct{}{}
	for _, row := range appliedRows {
		applied[X.ToS(row["version"])] = struct{}{}
	}

	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	names := make([]string, 0, len(entries))
	for _, entry := range entries {
		if !entry.IsDir() && strings.HasSuffix(entry.Name(), ".sql") {
			names = append(names, entry.Name())
		}
	}
	sort.Strings(names)
	for _, name := range names {
		if _, done := applied[name]; done {
			continue
		}
		path := filepath.Join(dir, name)
		raw, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		for _, stmt := range splitSQLStatements(string(raw)) {
			if strings.TrimSpace(stmt) == "" {
				continue
			}
			if err := s.Exec(stmt); err != nil {
				return fmt.Errorf("%s: %w", name, err)
			}
		}
		if err := s.Exec("INSERT INTO schema_migrations (version, applied_at) VALUES (" + quoteSQL(name) + ", now())"); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) LoadExistingEntries() (map[string]string, error) {
	entries, err := s.LoadEntries()
	if err != nil {
		return nil, err
	}
	out := make(map[string]string, len(entries))
	for _, entry := range entries {
		out[entry.Path] = entry.Fingerprint
	}
	return out, nil
}

func (s *Store) LoadEntries() ([]FileEntry, error) {
	rows, err := s.Query("SELECT path, dir, base, ext, root, rootKind, is_dir, size, subtree_size, subtree_files, subtree_dirs, toString(modified_at) AS modifiedAt, fingerprint, content FROM entries FORMAT JSONEachRow")
	if err != nil {
		if strings.Contains(err.Error(), "doesn't exist") {
			return []FileEntry{}, nil
		}
		return nil, err
	}
	return fileEntriesFromRows(rows), nil
}

func fileEntriesFromRows(rows []map[string]any) []FileEntry {
	out := make([]FileEntry, 0, len(rows))
	for _, row := range rows {
		modifiedAt, _ := time.Parse(clickHouseTimeLayout, X.ToS(row["modifiedAt"]))
		out = append(out, FileEntry{
			Path:         X.ToS(row["path"]),
			Dir:          X.ToS(row["dir"]),
			Base:         X.ToS(row["base"]),
			Ext:          X.ToS(row["ext"]),
			Root:         X.ToS(row["root"]),
			RootKind:     X.ToS(row["rootKind"]),
			IsDir:        uint8(X.ToI(row["is_dir"])),
			Size:         X.ToI(row["size"]),
			SubtreeSize:  X.ToI(row["subtree_size"]),
			SubtreeFiles: int(X.ToI(row["subtree_files"])),
			SubtreeDirs:  int(X.ToI(row["subtree_dirs"])),
			ModifiedAt:   modifiedAt.UTC(),
			Fingerprint:  X.ToS(row["fingerprint"]),
			Content:      X.ToS(row["content"]),
		})
	}
	return out
}

func (s *Store) ReplaceEntries(entries []FileEntry) error {
	if err := s.Exec("TRUNCATE TABLE entries"); err != nil {
		return err
	}
	return s.insertEntries(entries)
}

func (s *Store) insertEntries(entries []FileEntry) error {
	if len(entries) == 0 {
		return nil
	}
	const batchSize = 500
	for start := 0; start < len(entries); start += batchSize {
		end := start + batchSize
		if end > len(entries) {
			end = len(entries)
		}
		var b strings.Builder
		for _, entry := range entries[start:end] {
			raw, err := marshalEntryForClickHouse(entry)
			if err != nil {
				return err
			}
			b.Write(raw)
			b.WriteByte('\n')
		}
		if err := s.Insert("INSERT INTO entries FORMAT JSONEachRow", b.String()); err != nil {
			return err
		}
	}
	return nil
}

// LoadExactEntries avoids reading an entire staging tree for a loose video.
func (s *Store) LoadExactEntries(paths []string) ([]FileEntry, error) {
	if len(paths) == 0 {
		return nil, fmt.Errorf("expected selected index paths")
	}
	quoted := make([]string, 0, len(paths))
	for _, path := range paths {
		if !filepath.IsAbs(path) || filepath.Clean(path) != path || path == "/" {
			return nil, fmt.Errorf("expected clean absolute index paths")
		}
		quoted = append(quoted, quoteSQL(path))
	}
	rows, err := s.Query("SELECT path, dir, base, ext, root, rootKind, is_dir, size, subtree_size, subtree_files, subtree_dirs, toString(modified_at) AS modifiedAt, fingerprint, content FROM entries WHERE path IN (" + strings.Join(quoted, ", ") + ") FORMAT JSONEachRow")
	if err != nil {
		return nil, err
	}
	return fileEntriesFromRows(rows), nil
}

func (s *Store) LoadEntriesUnder(path string) ([]FileEntry, error) {
	path = filepath.Clean(strings.TrimSpace(path))
	if path == "." || path == string(filepath.Separator) || path == "" {
		return nil, fmt.Errorf("index scope must be a non-root absolute path")
	}
	query := "SELECT path, dir, base, ext, root, rootKind, is_dir, size, subtree_size, subtree_files, subtree_dirs, toString(modified_at) AS modifiedAt, fingerprint, content FROM entries WHERE path = " + quoteSQL(path) + " OR startsWith(path, concat(" + quoteSQL(path) + ", '/')) ORDER BY path FORMAT JSONEachRow"
	rows, err := s.Query(query)
	if err != nil {
		return nil, err
	}
	return fileEntriesFromRows(rows), nil
}

// InsertNewSubtree adds a detached import without deleting existing inventory.
func (s *Store) InsertNewSubtree(path string, entries []FileEntry) error {
	old, err := s.LoadEntriesUnder(path)
	if err != nil {
		return err
	}
	if len(old) != 0 {
		return fmt.Errorf("scope already indexed: %s", path)
	}
	return s.insertEntries(entries)
}

func (s *Store) ReplaceSubtree(path string, entries []FileEntry) error {
	path = filepath.Clean(strings.TrimSpace(path))
	if path == "." || path == string(filepath.Separator) || path == "" {
		return fmt.Errorf("index scope must be a non-root absolute path")
	}
	query := "ALTER TABLE entries DELETE WHERE path = " + quoteSQL(path) + " OR startsWith(path, concat(" + quoteSQL(path) + ", '/')) SETTINGS mutations_sync=2"
	if err := s.Exec(query); err != nil {
		return err
	}
	return s.insertEntries(entries)
}

func (s *Store) RefreshDirectoryStats(paths []string) error {
	return s.refreshDirectoryStats(paths, nil)
}

// RefreshMoveStats repairs the moved directory itself as well as both parent
// chains. For a file destination the directory-only UPDATE ignores that row.
func (s *Store) RefreshMoveStats(source, destination string) error {
	return s.refreshDirectoryStats([]string{source, destination}, []string{destination})
}

// RefreshRenamedDirectory repairs stale totals without rescanning unchanged parents.
func (s *Store) RefreshRenamedDirectory(destination string) error {
	return s.refreshDirectoryStats(nil, []string{destination})
}

func (s *Store) refreshDirectoryStats(paths, directories []string) error {
	ancestors := make(map[string]struct{})
	for _, dir := range directories {
		if filepath.IsAbs(dir) && filepath.Clean(dir) != string(filepath.Separator) {
			ancestors[filepath.Clean(dir)] = struct{}{}
		}
	}
	for _, path := range paths {
		path = filepath.Clean(strings.TrimSpace(path))
		if !filepath.IsAbs(path) || path == string(filepath.Separator) || path == "." {
			continue
		}
		for parent := filepath.Dir(path); parent != "." && parent != string(filepath.Separator); parent = filepath.Dir(parent) {
			ancestors[parent] = struct{}{}
		}
	}
	if len(ancestors) == 0 {
		return nil
	}
	ordered := make([]string, 0, len(ancestors))
	for path := range ancestors {
		ordered = append(ordered, path)
	}
	sort.Strings(ordered)
	quoted := make([]string, 0, len(ordered))
	for _, path := range ordered {
		quoted = append(quoted, quoteSQL(path))
	}
	query := "SELECT ancestor, sumIf(size, is_dir = 0) AS subtreeSize, countIf(is_dir = 0) AS subtreeFiles, greatest(toInt64(countIf(is_dir = 1)) - 1, 0) AS subtreeDirs FROM entries ARRAY JOIN [" + strings.Join(quoted, ", ") + "] AS ancestor WHERE path = ancestor OR startsWith(path, concat(ancestor, '/')) GROUP BY ancestor FORMAT JSONEachRow"
	rows, err := s.Query(query)
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return nil
	}
	sizeCases := make([]string, 0, len(rows)*2)
	fileCases := make([]string, 0, len(rows)*2)
	dirCases := make([]string, 0, len(rows)*2)
	pathsInQuery := make([]string, 0, len(rows))
	for _, row := range rows {
		path := X.ToS(row["ancestor"])
		pathsInQuery = append(pathsInQuery, quoteSQL(path))
		condition := "path = " + quoteSQL(path)
		sizeCases = append(sizeCases, condition, strconv.FormatInt(X.ToI(row["subtreeSize"]), 10))
		fileCases = append(fileCases, condition, strconv.FormatInt(X.ToI(row["subtreeFiles"]), 10))
		dirCases = append(dirCases, condition, strconv.FormatInt(X.ToI(row["subtreeDirs"]), 10))
	}
	return s.Exec("ALTER TABLE entries UPDATE subtree_size = multiIf(" + strings.Join(sizeCases, ", ") + ", subtree_size), subtree_files = multiIf(" + strings.Join(fileCases, ", ") + ", subtree_files), subtree_dirs = multiIf(" + strings.Join(dirCases, ", ") + ", subtree_dirs) WHERE is_dir = 1 AND path IN (" + strings.Join(pathsInQuery, ", ") + ") SETTINGS mutations_sync=2")
}

func (s *Store) LibrarySnapshot(roots, mediaExtensions []string) ([]LibraryIndexEntry, error) {
	cleanRoots := make([]string, 0, len(roots))
	seen := make(map[string]struct{}, len(roots))
	for _, root := range roots {
		root = filepath.Clean(strings.TrimSpace(root))
		if root == "." || root == string(filepath.Separator) || root == "" {
			continue
		}
		if _, ok := seen[root]; ok {
			continue
		}
		seen[root] = struct{}{}
		cleanRoots = append(cleanRoots, root)
	}
	if len(cleanRoots) == 0 {
		return []LibraryIndexEntry{}, nil
	}
	sort.Strings(cleanRoots)
	cleanExtensions := make([]string, 0, len(mediaExtensions))
	seenExtensions := make(map[string]struct{}, len(mediaExtensions))
	for _, extension := range mediaExtensions {
		extension = strings.ToLower(strings.TrimSpace(extension))
		if extension == "" {
			continue
		}
		if !strings.HasPrefix(extension, ".") {
			extension = "." + extension
		}
		if _, ok := seenExtensions[extension]; ok {
			continue
		}
		seenExtensions[extension] = struct{}{}
		cleanExtensions = append(cleanExtensions, quoteSQL(extension))
	}
	sort.Strings(cleanExtensions)
	paths := make([]string, 0, len(cleanRoots)*2)
	for _, root := range cleanRoots {
		paths = append(paths, "path = "+quoteSQL(root), "startsWith(path, concat("+quoteSQL(root)+", '/'))")
	}
	mediaClause := "0"
	if len(cleanExtensions) > 0 {
		mediaClause = "ext IN (" + strings.Join(cleanExtensions, ", ") + ")"
	}
	query := "SELECT path, dir, base, ext, root, rootKind, is_dir, size, toUnixTimestamp64Milli(modified_at) AS modifiedAt FROM entries WHERE (is_dir = 1 OR " + mediaClause + ") AND (" + strings.Join(paths, " OR ") + ") ORDER BY path FORMAT JSONEachRow"
	rows, err := s.Query(query)
	if err != nil {
		return nil, err
	}
	out := make([]LibraryIndexEntry, 0, len(rows))
	for _, row := range rows {
		out = append(out, LibraryIndexEntry{
			Path:       X.ToS(row["path"]),
			Dir:        X.ToS(row["dir"]),
			Base:       X.ToS(row["base"]),
			Ext:        X.ToS(row["ext"]),
			Root:       X.ToS(row["root"]),
			RootKind:   X.ToS(row["rootKind"]),
			IsDir:      uint8(X.ToI(row["is_dir"])),
			Size:       X.ToI(row["size"]),
			ModifiedAt: X.ToI(row["modifiedAt"]),
		})
	}
	return out, nil
}

func (s *Store) LibrarySnapshotByTitleHints(roots, mediaExtensions, titleHints []string) ([]LibraryIndexEntry, error) {
	if len(roots) > MaxLibrarySnapshotRoots {
		return nil, fmt.Errorf("provide no more than %d library roots", MaxLibrarySnapshotRoots)
	}
	if len(titleHints) > MaxLibrarySnapshotTitleHints {
		return nil, fmt.Errorf("provide no more than %d library title hints", MaxLibrarySnapshotTitleHints)
	}
	for _, root := range roots {
		if len(root) > MaxLibrarySnapshotRootBytes {
			return nil, fmt.Errorf("library root exceeds %d bytes", MaxLibrarySnapshotRootBytes)
		}
	}
	for _, hint := range titleHints {
		if len(hint) > MaxLibrarySnapshotTitleHintBytes {
			return nil, fmt.Errorf("library title hint exceeds %d bytes", MaxLibrarySnapshotTitleHintBytes)
		}
	}

	cleanRoots := make([]string, 0, len(roots))
	seenRoots := make(map[string]struct{}, len(roots))
	for _, root := range roots {
		root = filepath.Clean(strings.TrimSpace(root))
		if root == "." || root == string(filepath.Separator) || root == "" {
			continue
		}
		if _, exists := seenRoots[root]; exists {
			continue
		}
		seenRoots[root] = struct{}{}
		cleanRoots = append(cleanRoots, root)
	}
	if len(cleanRoots) == 0 {
		return []LibraryIndexEntry{}, nil
	}
	sort.Strings(cleanRoots)
	quotedRoots := make([]string, 0, len(cleanRoots))
	for _, root := range cleanRoots {
		quotedRoots = append(quotedRoots, quoteSQL(root))
	}

	cleanExtensions := make([]string, 0, len(mediaExtensions))
	seenExtensions := make(map[string]struct{}, len(mediaExtensions))
	for _, extension := range mediaExtensions {
		extension = strings.ToLower(strings.TrimSpace(extension))
		if extension == "" {
			continue
		}
		if !strings.HasPrefix(extension, ".") {
			extension = "." + extension
		}
		if _, exists := seenExtensions[extension]; exists {
			continue
		}
		seenExtensions[extension] = struct{}{}
		cleanExtensions = append(cleanExtensions, quoteSQL(extension))
	}
	sort.Strings(cleanExtensions)
	mediaClause := "0"
	if len(cleanExtensions) > 0 {
		mediaClause = "ext IN (" + strings.Join(cleanExtensions, ", ") + ")"
	}

	normalizedHints := NormalizeLibraryTitleHints(titleHints)
	columns := "path, dir, base, ext, root, rootKind, is_dir, size, toUnixTimestamp64Milli(modified_at) AS modifiedAt"
	rowsByPath := make(map[string]map[string]any)
	if len(normalizedHints) == 0 {
		query := "SELECT " + columns + " FROM entries WHERE path IN (" + strings.Join(quotedRoots, ", ") + ") ORDER BY path FORMAT JSONEachRow"
		rows, err := s.Query(query)
		if err != nil {
			return nil, err
		}
		for _, row := range rows {
			rowsByPath[X.ToS(row["path"])] = row
		}
	} else {
		rootArray := "[" + strings.Join(quotedRoots, ", ") + "]"
		rootRanges := make([]string, 0, len(quotedRoots))
		for _, root := range quotedRoots {
			rootRanges = append(rootRanges, "startsWith(path, concat("+root+", '/'))")
		}
		rootRangeClause := "(" + strings.Join(rootRanges, " OR ") + ")"
		for start := 0; start < len(normalizedHints); start += LibrarySnapshotTitleHintBatchSize {
			end := start + LibrarySnapshotTitleHintBatchSize
			if end > len(normalizedHints) {
				end = len(normalizedHints)
			}
			quotedHints := make([]string, 0, end-start)
			for _, hint := range normalizedHints[start:end] {
				quotedHints = append(quotedHints, quoteSQL(hint))
			}
			hintArray := "[" + strings.Join(quotedHints, ", ") + "]"
			query := "WITH " + rootArray + " AS requestedRoots, " + hintArray + " AS titleHints, " +
				"matchingSubtrees AS (SELECT DISTINCT concat(matchedRoot, '/', arrayElement(splitByChar('/', substring(path, length(matchedRoot) + 2)), 1)) AS topLevel " +
				"FROM (SELECT path, base, arrayFirst(requestedRoot -> startsWith(path, concat(requestedRoot, '/')), requestedRoots) AS matchedRoot " +
				"FROM entries WHERE " + rootRangeClause + " AND (is_dir = 1 OR " + mediaClause + ")) " +
				"WHERE matchedRoot != '' AND arrayExists(titleHint -> position(replaceRegexpAll(lowerUTF8(base), '[^a-z0-9]', ''), titleHint) > 0, titleHints)) " +
				"SELECT " + columns + " FROM entries WHERE (has(requestedRoots, path) OR arrayExists(topLevel -> path = topLevel OR startsWith(path, concat(topLevel, '/')), " +
				"(SELECT groupArray(topLevel) FROM matchingSubtrees))) AND (is_dir = 1 OR " + mediaClause + ") ORDER BY path FORMAT JSONEachRow"
			rows, err := s.Query(query)
			if err != nil {
				return nil, err
			}
			for _, row := range rows {
				rowsByPath[X.ToS(row["path"])] = row
			}
		}
	}

	paths := make([]string, 0, len(rowsByPath))
	for path := range rowsByPath {
		paths = append(paths, path)
	}
	sort.Strings(paths)
	out := make([]LibraryIndexEntry, 0, len(paths))
	for _, path := range paths {
		row := rowsByPath[path]
		out = append(out, LibraryIndexEntry{
			Path:       X.ToS(row["path"]),
			Dir:        X.ToS(row["dir"]),
			Base:       X.ToS(row["base"]),
			Ext:        X.ToS(row["ext"]),
			Root:       X.ToS(row["root"]),
			RootKind:   X.ToS(row["rootKind"]),
			IsDir:      uint8(X.ToI(row["is_dir"])),
			Size:       X.ToI(row["size"]),
			ModifiedAt: X.ToI(row["modifiedAt"]),
		})
	}
	return out, nil
}

func (s *Store) RenameEntries(oldPath, newPath string) error {
	return s.RenameEntriesMany([]PathMove{{SourcePath: oldPath, DestinationPath: newPath}})
}

type PathMove struct {
	SourcePath          string
	DestinationPath     string
	DestinationRoot     string
	DestinationRootKind string
}

func (s *Store) RenameEntriesMany(moves []PathMove) error {
	valid := make([]PathMove, 0, len(moves))
	for _, move := range moves {
		move.SourcePath = filepath.Clean(move.SourcePath)
		move.DestinationPath = filepath.Clean(move.DestinationPath)
		move.DestinationRoot = filepath.Clean(move.DestinationRoot)
		if move.SourcePath != "." && move.DestinationPath != "." && move.SourcePath != move.DestinationPath {
			valid = append(valid, move)
		}
	}
	if len(valid) == 0 {
		return nil
	}
	sort.Slice(valid, func(i, j int) bool { return len(valid[i].SourcePath) > len(valid[j].SourcePath) })
	conditions := make([]string, 0, len(valid)*2)
	pathCases := make([]string, 0, len(valid)*2+1)
	rootCases := make([]string, 0, len(valid)+1)
	rootKindCases := make([]string, 0, len(valid)+1)
	for _, move := range valid {
		pathEq := "path = " + quoteSQL(move.SourcePath)
		pathChild := "startsWith(path, concat(" + quoteSQL(move.SourcePath) + ", '/'))"
		conditions = append(conditions, pathEq, pathChild)
		pathCases = append(pathCases,
			pathEq, quoteSQL(move.DestinationPath),
			pathChild, "concat("+quoteSQL(move.DestinationPath)+", substring(path, "+strconv.Itoa(len(move.SourcePath)+1)+"))",
		)
		if move.DestinationRoot != "." && move.DestinationRoot != "" {
			rootCases = append(rootCases, "("+pathEq+" OR "+pathChild+")", quoteSQL(move.DestinationRoot))
			if move.DestinationRootKind != "" {
				rootKindCases = append(rootKindCases, "("+pathEq+" OR "+pathChild+")", quoteSQL(move.DestinationRootKind))
			}
		}
	}
	pathExpr := "multiIf(" + strings.Join(pathCases, ", ") + ", path)"
	rootExpr := "root"
	if len(rootCases) > 0 {
		rootExpr = "multiIf(" + strings.Join(rootCases, ", ") + ", root)"
	}
	rootKindExpr := "rootKind"
	if len(rootKindCases) > 0 {
		rootKindExpr = "multiIf(" + strings.Join(rootKindCases, ", ") + ", rootKind)"
	}
	baseExpr := "arrayElement(splitByChar('/', " + pathExpr + "), -1)"
	dirExpr := "if(replaceRegexpOne(" + pathExpr + ", '/[^/]*$', '') = '', '/', replaceRegexpOne(" + pathExpr + ", '/[^/]*$', ''))"
	extExpr := "lowerUTF8(extract(" + baseExpr + ", '\\\\.[^.]+$'))"
	contentValue := "if(is_dir = 1, " + baseExpr + ", if(" + rootExpr + " = '/', substring(" + pathExpr + ", 2), substring(" + pathExpr + ", length(" + rootExpr + ") + 2)))"
	contentExpr := clickHouseIndexableText(contentValue)
	const unchanged = "is_dir, size, subtree_size, subtree_files, subtree_dirs, modified_at, fingerprint"
	columns := "path, dir, base, ext, root, rootKind, " + unchanged + ", content"
	selectValues := strings.Join([]string{pathExpr, dirExpr, baseExpr, extExpr, rootExpr, rootKindExpr, unchanged, contentExpr}, ", ")
	where := strings.Join(conditions, " OR ")
	insertQuery := "INSERT INTO entries (" + columns + ") SELECT " + selectValues + " FROM entries WHERE " + where
	if err := s.Exec(insertQuery); err != nil {
		return err
	}
	return s.Exec("ALTER TABLE entries DELETE WHERE " + where + " SETTINGS mutations_sync=2")
}

func (s *Store) RemoveEntries(paths []string) error {
	roots := make([]string, 0, len(paths))
	for _, path := range paths {
		clean := filepath.Clean(path)
		if clean != "." && clean != string(filepath.Separator) {
			roots = append(roots, clean)
		}
	}
	if len(roots) == 0 {
		return nil
	}
	sort.Strings(roots)
	conditions := make([]string, 0, len(roots)*2)
	for _, root := range roots {
		conditions = append(conditions,
			"path = "+quoteSQL(root),
			"startsWith(path, concat("+quoteSQL(root)+", '/'))",
		)
	}
	return s.Exec("ALTER TABLE entries DELETE WHERE " + strings.Join(conditions, " OR ") + " SETTINGS mutations_sync=2")
}

func clickHouseIndexableText(value string) string {
	for _, char := range []string{"_", ".", "/", "[", "]", "(", ")", "-", "="} {
		value = "replaceAll(" + value + ", " + quoteSQL(char) + ", ' ')"
	}
	return "lowerUTF8(" + value + ")"
}

func (s *Store) BackupEntries(path string) error {
	entries, err := s.LoadEntries()
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	w := bufio.NewWriter(f)
	defer w.Flush()
	for _, entry := range entries {
		raw, err := json.Marshal(entry)
		if err != nil {
			return err
		}
		if _, err := w.Write(raw); err != nil {
			return err
		}
		if err := w.WriteByte('\n'); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) RestoreEntries(path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	scanner := bufio.NewScanner(f)
	entries := make([]FileEntry, 0, 1024)
	for scanner.Scan() {
		line := bytes.TrimSpace(scanner.Bytes())
		if len(line) == 0 {
			continue
		}
		var entry FileEntry
		if err := json.Unmarshal(line, &entry); err != nil {
			return err
		}
		entries = append(entries, entry)
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return s.ReplaceEntries(entries)
}

func (s *Store) InsertManageHistory(entry ManageHistoryEntry) error {
	payload := map[string]any{
		"id":                entry.ID,
		"action":            entry.Action,
		"status":            entry.Status,
		"src_path":          entry.SrcPath,
		"dst_path":          entry.DstPath,
		"dst_dir":           entry.DstDir,
		"videos_only":       boolToUInt8(entry.VideosOnly),
		"watched_count":     entry.WatchedCount,
		"remove_empty_dirs": boolToUInt8(entry.RemoveEmptyDirs),
		"message":           entry.Message,
		"created_at":        entry.CreatedAt,
		"started_at":        entry.StartedAt,
		"finished_at":       entry.FinishedAt,
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	return s.Insert("INSERT INTO manage_history FORMAT JSONEachRow", string(raw)+"\n")
}

func (s *Store) ListManageHistory(limit int) ([]ManageHistoryEntry, error) {
	if limit <= 0 {
		limit = 100
	}
	rows, err := s.Query("SELECT id, action, status, src_path, dst_path, dst_dir, videos_only, watched_count, remove_empty_dirs, message, toString(created_at) AS createdAt, toString(started_at) AS startedAt, toString(finished_at) AS finishedAt FROM manage_history ORDER BY created_at DESC LIMIT " + strconv.Itoa(limit) + " FORMAT JSONEachRow")
	if err != nil {
		if strings.Contains(err.Error(), "doesn't exist") {
			return []ManageHistoryEntry{}, nil
		}
		return nil, err
	}
	out := make([]ManageHistoryEntry, 0, len(rows))
	for _, row := range rows {
		out = append(out, ManageHistoryEntry{
			ID:              X.ToS(row["id"]),
			Action:          X.ToS(row["action"]),
			Status:          X.ToS(row["status"]),
			SrcPath:         X.ToS(row["src_path"]),
			DstPath:         X.ToS(row["dst_path"]),
			DstDir:          X.ToS(row["dst_dir"]),
			VideosOnly:      X.ToI(row["videos_only"]) != 0,
			WatchedCount:    int(X.ToI(row["watched_count"])),
			RemoveEmptyDirs: X.ToI(row["remove_empty_dirs"]) != 0,
			Message:         X.ToS(row["message"]),
			CreatedAt:       X.ToS(row["createdAt"]),
			StartedAt:       X.ToS(row["startedAt"]),
			FinishedAt:      X.ToS(row["finishedAt"]),
		})
	}
	return out, nil
}

func (s *Store) GetManageHistory(id string) (ManageHistoryEntry, error) {
	rows, err := s.Query("SELECT id, action, status, src_path, dst_path, dst_dir, videos_only, watched_count, remove_empty_dirs, message, toString(created_at) AS createdAt, toString(started_at) AS startedAt, toString(finished_at) AS finishedAt FROM manage_history WHERE id = " + quoteSQL(id) + " ORDER BY created_at DESC LIMIT 1 FORMAT JSONEachRow")
	if err != nil {
		return ManageHistoryEntry{}, err
	}
	if len(rows) == 0 {
		return ManageHistoryEntry{}, os.ErrNotExist
	}
	row := rows[0]
	return ManageHistoryEntry{
		ID:              X.ToS(row["id"]),
		Action:          X.ToS(row["action"]),
		Status:          X.ToS(row["status"]),
		SrcPath:         X.ToS(row["src_path"]),
		DstPath:         X.ToS(row["dst_path"]),
		DstDir:          X.ToS(row["dst_dir"]),
		VideosOnly:      X.ToI(row["videos_only"]) != 0,
		WatchedCount:    int(X.ToI(row["watched_count"])),
		RemoveEmptyDirs: X.ToI(row["remove_empty_dirs"]) != 0,
		Message:         X.ToS(row["message"]),
		CreatedAt:       X.ToS(row["createdAt"]),
		StartedAt:       X.ToS(row["startedAt"]),
		FinishedAt:      X.ToS(row["finishedAt"]),
	}, nil
}

func boolToUInt8(v bool) int {
	if v {
		return 1
	}
	return 0
}

func searchWhere(q, kind string) []string {
	var where []string
	kind = strings.TrimSpace(strings.ToLower(kind))
	tokens := searchTokens(q)
	compact := compactSearchToken(q)
	useCompact := shouldUseCompactSearch(q, tokens, compact)
	if useCompact {
		where = append(where, "positionCaseInsensitiveUTF8(replaceRegexpAll(content, '[^0-9A-Za-z]+', ''), "+quoteSQL(compact)+") > 0")
	} else if len(tokens) > 0 {
		tokenCounts := make(map[string]int, len(tokens))
		for _, token := range tokens {
			tokenCounts[token]++
		}
		tokenClauses := make([]string, 0, len(tokenCounts))
		for token, count := range tokenCounts {
			if count > 1 {
				needle := quoteSQL(strings.ToLower(token))
				switch kind {
				case "file":
					tokenClauses = append(tokenClauses, "(countSubstrings(lowerUTF8(base), "+needle+") >= "+strconv.Itoa(count)+")")
				case "dir":
					tokenClauses = append(tokenClauses, "(countSubstrings(lowerUTF8(content), "+needle+") >= "+strconv.Itoa(count)+")")
				default:
					tokenClauses = append(tokenClauses, "((is_dir = 0 AND countSubstrings(lowerUTF8(base), "+needle+") >= "+strconv.Itoa(count)+") OR (is_dir = 1 AND countSubstrings(lowerUTF8(content), "+needle+") >= "+strconv.Itoa(count)+"))")
				}
				continue
			}
			tokenClauses = append(tokenClauses, "(hasTokenCaseInsensitive(content, "+quoteSQL(token)+") OR positionCaseInsensitiveUTF8(lowerUTF8(content), "+quoteSQL(strings.ToLower(token))+") > 0)")
		}
		where = append(where, strings.Join(tokenClauses, " AND "))
	}
	if kind == "" || kind == "all" {
		return where
	}
	switch kind {
	case "dir":
		where = append(where, "is_dir = 1")
	case "file":
		where = append(where, "is_dir = 0")
	}
	return where
}

func (s *Store) Search(q, kind string, limit int) ([]SearchResult, error) {
	page, err := s.SearchPage(q, kind, limit, 0)
	if err != nil {
		return nil, err
	}
	return page.Rows, nil
}

func (s *Store) SearchPage(q, kind string, limit, offset int) (SearchPage, error) {
	where := searchWhere(q, kind)
	baseQuery := " FROM entries"
	if len(where) > 0 {
		baseQuery += " WHERE " + strings.Join(where, " AND ")
	}
	countRows, err := s.Query("SELECT count() AS total" + baseQuery + " FORMAT JSONEachRow")
	if err != nil {
		return SearchPage{}, err
	}
	total := 0
	if len(countRows) > 0 {
		total = int(X.ToI(countRows[0]["total"]))
	}
	orderBy := searchOrder(q)
	query := "SELECT path, base, root, rootKind, is_dir, if(is_dir = 1, subtree_size, size) AS effectiveSize, subtree_files, subtree_dirs, toString(modified_at) AS modifiedAt, fingerprint" + baseQuery +
		" ORDER BY " + orderBy + " LIMIT " + strconv.Itoa(limit) + " OFFSET " + strconv.Itoa(offset) + " FORMAT JSONEachRow"

	rows, err := s.Query(query)
	if err != nil {
		return SearchPage{}, err
	}
	res := make([]SearchResult, 0, len(rows))
	for _, row := range rows {
		isDir := uint8(X.ToI(row["is_dir"]))
		fileCount := 1
		dirCount := 0
		if isDir == 1 {
			fileCount = int(X.ToI(row["subtree_files"]))
			dirCount = int(X.ToI(row["subtree_dirs"]))
		}
		res = append(res, SearchResult{
			Path:        X.ToS(row["path"]),
			DisplayPath: displayPath(X.ToS(row["root"]), X.ToS(row["path"])),
			Base:        X.ToS(row["base"]),
			Root:        filepath.Base(filepath.Clean(X.ToS(row["root"]))),
			RootKind:    X.ToS(row["rootKind"]),
			IsDir:       isDir,
			Size:        X.ToI(row["effectiveSize"]),
			FileCount:   fileCount,
			DirCount:    dirCount,
			ModifiedAt:  X.ToS(row["modifiedAt"]),
			Fingerprint: X.ToS(row["fingerprint"]),
		})
	}
	return SearchPage{Rows: res, Total: total}, nil
}

func searchOrder(q string) string {
	lowerQ := strings.ToLower(strings.TrimSpace(q))
	compact := compactSearchToken(q)
	order := make([]string, 0, 8)
	if compact != "" {
		compactBase := "replaceRegexpAll(lowerUTF8(base), '[^0-9A-Za-z]+', '')"
		compactPos := "positionCaseInsensitiveUTF8(" + compactBase + ", " + quoteSQL(compact) + ")"
		order = append(order,
			"("+compactPos+" > 0) DESC",
			"if("+compactPos+" = 0, 1000000, "+compactPos+") ASC",
		)
	}
	if lowerQ != "" {
		basePos := "positionCaseInsensitiveUTF8(lowerUTF8(base), " + quoteSQL(lowerQ) + ")"
		contentPos := "positionCaseInsensitiveUTF8(lowerUTF8(content), " + quoteSQL(lowerQ) + ")"
		order = append(order,
			"("+basePos+" > 0) DESC",
			"if("+basePos+" = 0, 1000000, "+basePos+") ASC",
			"("+contentPos+" > 0) DESC",
			"if("+contentPos+" = 0, 1000000, "+contentPos+") ASC",
		)
	}
	order = append(order, "modified_at DESC", "base ASC")
	return strings.Join(order, ", ")
}

func (s *Store) Browse(path string, roots []string) ([]BrowseEntry, error) {
	var query string
	if strings.TrimSpace(path) == "" {
		parts := make([]string, 0, len(roots))
		for _, root := range roots {
			root = filepath.Clean(strings.TrimSpace(root))
			if root != "" {
				parts = append(parts, quoteSQL(root))
			}
		}
		if len(parts) == 0 {
			return nil, nil
		}
		query = "SELECT path, base, is_dir, size, subtree_size, subtree_files, subtree_dirs, toString(modified_at) AS modifiedAt FROM entries WHERE path IN (" + strings.Join(parts, ",") + ") ORDER BY path FORMAT JSONEachRow"
	} else {
		query = "SELECT path, base, is_dir, size, subtree_size, subtree_files, subtree_dirs, toString(modified_at) AS modifiedAt FROM entries WHERE dir = " + quoteSQL(filepath.Clean(path)) + " ORDER BY is_dir DESC, base ASC FORMAT JSONEachRow"
	}
	rows, err := s.Query(query)
	if err != nil {
		return nil, err
	}
	out := make([]BrowseEntry, 0, len(rows))
	for _, row := range rows {
		isDir := uint8(X.ToI(row["is_dir"])) == 1
		size := X.ToI(row["size"])
		fileCount := 1
		dirCount := 0
		if isDir {
			size = X.ToI(row["subtree_size"])
			fileCount = int(X.ToI(row["subtree_files"]))
			dirCount = int(X.ToI(row["subtree_dirs"]))
		}
		out = append(out, BrowseEntry{
			Path:       X.ToS(row["path"]),
			Base:       X.ToS(row["base"]),
			IsDir:      isDir,
			Size:       size,
			FileCount:  fileCount,
			DirCount:   dirCount,
			ModifiedAt: X.ToS(row["modifiedAt"]),
		})
	}
	return out, nil
}

func searchTokens(q string) []string {
	q = strings.ToLower(strings.TrimSpace(q))
	if q == "" {
		return nil
	}
	fields := strings.Fields(strings.NewReplacer(
		"/", " ",
		"_", " ",
		".", " ",
		"-", " ",
		"[", " ",
		"]", " ",
		"(", " ",
		")", " ",
		"=", " ",
	).Replace(q))
	out := make([]string, 0, len(fields))
	for _, field := range fields {
		if len(field) >= 2 {
			out = append(out, field)
		}
	}
	return out
}

func compactSearchToken(q string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(q) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		}
	}
	return b.String()
}

func shouldUseCompactSearch(q string, tokens []string, compact string) bool {
	if compact == "" {
		return false
	}
	for _, r := range q {
		if unicode.IsPunct(r) || unicode.IsSymbol(r) {
			return true
		}
	}
	for _, token := range strings.Fields(strings.ToLower(q)) {
		token = strings.TrimSpace(token)
		if len(token) == 1 {
			return true
		}
	}
	return len(tokens) == 0
}

func displayPath(root, path string) string {
	root = filepath.Clean(root)
	path = filepath.Clean(path)
	rel, err := filepath.Rel(root, path)
	if err != nil || rel == "." || rel == "" || strings.HasPrefix(rel, "..") {
		return filepath.Base(path)
	}
	return filepath.ToSlash(filepath.Join(filepath.Base(root), rel))
}

func (s *Store) Duplicates() ([]DuplicateGroup, error) {
	query := `
SELECT fingerprint, size, groupArray(path) AS paths
FROM entries
WHERE is_dir = 0 AND fingerprint != ''
GROUP BY fingerprint, size
HAVING count() > 1
ORDER BY size DESC
LIMIT 200
FORMAT JSONEachRow`
	rows, err := s.Query(query)
	if err != nil {
		return nil, err
	}
	out := make([]DuplicateGroup, 0, len(rows))
	for _, row := range rows {
		group := DuplicateGroup{
			Fingerprint: X.ToS(row["fingerprint"]),
			Size:        X.ToI(row["size"]),
			Paths:       toStringSlice(row["paths"]),
		}
		out = append(out, group)
	}
	return out, nil
}

func (s *Store) Exec(query string) error {
	return s.ExecRaw(query, s.cfg.ClickHouseDB)
}

func (s *Store) ExecRaw(query, db string) error {
	req, err := s.newRequest(query, db)
	if err != nil {
		return err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 300 {
		return fmt.Errorf("clickhouse %s: %s", resp.Status, strings.TrimSpace(string(body)))
	}
	return nil
}

func (s *Store) Insert(query, body string) error {
	req, err := s.newRequestWithBody(query, body, s.cfg.ClickHouseDB)
	if err != nil {
		return err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 300 {
		return fmt.Errorf("clickhouse %s: %s", resp.Status, strings.TrimSpace(string(raw)))
	}
	return nil
}

func (s *Store) Query(query string) ([]map[string]any, error) {
	req, err := s.newRequest(query, s.cfg.ClickHouseDB)
	if err != nil {
		return nil, err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 300 {
		return nil, fmt.Errorf("clickhouse %s: %s", resp.Status, strings.TrimSpace(string(body)))
	}
	if len(bytes.TrimSpace(body)) == 0 {
		return nil, nil
	}
	lines := bytes.Split(bytes.TrimSpace(body), []byte{'\n'})
	out := make([]map[string]any, 0, len(lines))
	for _, line := range lines {
		var row map[string]any
		if err := json.Unmarshal(line, &row); err != nil {
			return nil, err
		}
		out = append(out, row)
	}
	return out, nil
}

func (s *Store) MediaTextArtifactBySuffix(suffix string) (string, error) {
	suffix = strings.TrimSpace(suffix)
	if suffix == "" || !strings.HasPrefix(suffix, "/") {
		return "", fmt.Errorf("artifact suffix must be an absolute path suffix")
	}
	rows, err := s.Query("SELECT content FROM media_text_artifacts FINAL WHERE endsWith(path, " + quoteSQL(suffix) +
		") ORDER BY archive_version DESC LIMIT 1 FORMAT JSONEachRow")
	if err != nil {
		return "", err
	}
	if len(rows) == 0 {
		return "", nil
	}
	return X.ToS(rows[0]["content"]), nil
}

func (s *Store) newRequest(query, db string) (*http.Request, error) {
	return s.newRequestWithBody(query, "", db)
}

func (s *Store) newRequestWithBody(query, body, db string) (*http.Request, error) {
	chURL := s.cfg.ClickHouseURL + "/?wait_end_of_query=1"
	if db != "" {
		chURL += "&database=" + db
	}
	payload := query
	if body != "" {
		payload += "\n" + body
	}
	req, err := http.NewRequest(http.MethodPost, chURL, strings.NewReader(payload))
	if err != nil {
		return nil, err
	}
	req.SetBasicAuth(s.cfg.ClickHouseUser, s.cfg.ClickHousePass)
	req.Header.Set("Content-Type", "text/plain; charset=utf-8")
	return req, nil
}

func splitSQLStatements(raw string) []string {
	parts := strings.Split(raw, ";")
	out := make([]string, 0, len(parts))
	for _, part := range parts {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		out = append(out, part)
	}
	return out
}

func quoteSQL(s string) string {
	return "'" + strings.ReplaceAll(s, "'", "''") + "'"
}

func quoteIdent(s string) string {
	return "`" + strings.ReplaceAll(s, "`", "") + "`"
}

func toStringSlice(v any) []string {
	raw, ok := v.([]any)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		out = append(out, X.ToS(item))
	}
	return out
}

func marshalEntryForClickHouse(entry FileEntry) ([]byte, error) {
	return json.Marshal(map[string]any{
		"path":          entry.Path,
		"dir":           entry.Dir,
		"base":          entry.Base,
		"ext":           entry.Ext,
		"root":          entry.Root,
		"rootKind":      entry.RootKind,
		"is_dir":        entry.IsDir,
		"size":          entry.Size,
		"subtree_size":  entry.SubtreeSize,
		"subtree_files": entry.SubtreeFiles,
		"subtree_dirs":  entry.SubtreeDirs,
		"modified_at":   entry.ModifiedAt.UTC().Format(clickHouseTimeLayout),
		"fingerprint":   entry.Fingerprint,
		"content":       entry.Content,
	})
}

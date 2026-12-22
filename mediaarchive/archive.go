package mediaarchive

import (
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	_ "modernc.org/sqlite"
)

const (
	insertBatchRows  = 200
	insertBatchBytes = 8 << 20
	archiveTable     = "media_text_artifacts"
)

type ClickHouse interface {
	Insert(query, body string) error
	Query(query string) ([]map[string]any, error)
}

type Manager struct {
	db *sql.DB
	ch ClickHouse
}

type Summary struct {
	Planned     int64 `json:"planned"`
	Archived    int64 `json:"archived"`
	Retired     int64 `json:"retired"`
	Failed      int64 `json:"failed"`
	Bytes       int64 `json:"source_bytes"`
	RetireReady int64 `json:"retire_ready"`
}

type RetireItem struct {
	Path   string `json:"path"`
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

type source struct {
	Path       string
	Device     int64
	Inode      int64
	Size       int64
	MTimeNS    int64
	SHA256     string
	Version    int64
	ContentSHA string
	ContentLen int64
	Redacted   int64
	Status     string
}

type artifact struct {
	Path          string `json:"path"`
	Extension     string `json:"extension"`
	SourceSize    int64  `json:"source_size"`
	SourceMTimeNS int64  `json:"source_mtime_ns"`
	SourceSHA256  string `json:"source_sha256"`
	ContentSize   int64  `json:"content_size"`
	ContentSHA256 string `json:"content_sha256"`
	Encoding      string `json:"encoding"`
	Redacted      uint8  `json:"redacted"`
	Redactions    int64  `json:"redactions"`
	Content       string `json:"content"`
	ArchiveVer    uint64 `json:"archive_version"`
}

func Open(statePath string, ch ClickHouse) (*Manager, error) {
	if ch == nil {
		return nil, errors.New("ClickHouse store is required")
	}
	if err := os.MkdirAll(filepath.Dir(statePath), 0o700); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", statePath)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	for _, statement := range []string{
		"PRAGMA journal_mode=WAL",
		"PRAGMA synchronous=FULL",
		"PRAGMA busy_timeout=60000",
		`CREATE TABLE IF NOT EXISTS archive_sources (
			path TEXT PRIMARY KEY,
			device INTEGER NOT NULL,
			inode INTEGER NOT NULL,
			size INTEGER NOT NULL,
			mtime_ns INTEGER NOT NULL,
			source_sha256 TEXT NOT NULL,
			archive_version INTEGER NOT NULL,
			content_sha256 TEXT NOT NULL DEFAULT '',
			content_size INTEGER NOT NULL DEFAULT 0,
			redactions INTEGER NOT NULL DEFAULT 0,
			status TEXT NOT NULL,
			retire_batch TEXT NOT NULL DEFAULT '',
			last_error TEXT NOT NULL DEFAULT '',
			updated_at TEXT NOT NULL
		)`,
	} {
		if _, err := db.Exec(statement); err != nil {
			_ = db.Close()
			return nil, err
		}
	}
	return &Manager{db: db, ch: ch}, nil
}

func (m *Manager) Close() error { return m.db.Close() }

func (m *Manager) Plan(roots []string) (Summary, error) {
	paths, err := collectTextArtifacts(roots)
	if err != nil {
		return Summary{}, err
	}
	tx, err := m.db.Begin()
	if err != nil {
		return Summary{}, err
	}
	defer tx.Rollback()
	for _, path := range paths {
		identity, digest, err := fingerprint(path)
		if err != nil {
			return Summary{}, fmt.Errorf("fingerprint %s: %w", path, err)
		}
		var oldDevice, oldInode, oldSize, oldMTime, oldVersion int64
		var oldSHA, oldStatus string
		err = tx.QueryRow(`SELECT device,inode,size,mtime_ns,source_sha256,status,archive_version
			FROM archive_sources WHERE path=?`, path).
			Scan(&oldDevice, &oldInode, &oldSize, &oldMTime, &oldSHA, &oldStatus, &oldVersion)
		if err == nil && oldDevice == identity.device && oldInode == identity.inode &&
			oldSize == identity.size && oldMTime == identity.mtimeNS && oldSHA == digest {
			continue
		}
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return Summary{}, err
		}
		version := time.Now().UnixNano()
		if version <= oldVersion {
			version = oldVersion + 1
		}
		_, err = tx.Exec(`INSERT INTO archive_sources
			(path,device,inode,size,mtime_ns,source_sha256,archive_version,status,updated_at)
			VALUES(?,?,?,?,?,?,?,'planned',?)
			ON CONFLICT(path) DO UPDATE SET device=excluded.device,inode=excluded.inode,
			 size=excluded.size,mtime_ns=excluded.mtime_ns,source_sha256=excluded.source_sha256,
			 archive_version=excluded.archive_version,content_sha256='',content_size=0,redactions=0,
			 status='planned',retire_batch='',last_error='',updated_at=excluded.updated_at`,
			path, identity.device, identity.inode, identity.size, identity.mtimeNS, digest,
			version, time.Now().UTC().Format(time.RFC3339Nano))
		if err != nil {
			return Summary{}, err
		}
	}
	if err := tx.Commit(); err != nil {
		return Summary{}, err
	}
	return m.Status()
}

func (m *Manager) Archive() (Summary, error) {
	items, err := m.sources("status IN ('planned','failed')")
	if err != nil {
		return Summary{}, err
	}
	var batch []artifact
	batchSize := 0
	flush := func() error {
		if len(batch) == 0 {
			return nil
		}
		if err := m.insertAndVerify(batch); err != nil {
			batch = nil
			batchSize = 0
			return err
		}
		batch = nil
		batchSize = 0
		return nil
	}
	var firstErr error
	for _, item := range items {
		prepared, err := m.prepare(item)
		if err != nil {
			_ = m.fail(item.Path, err.Error())
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		encoded, err := json.Marshal(prepared)
		if err != nil {
			_ = m.fail(item.Path, "encode archive row failed")
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		if len(batch) > 0 && (len(batch) >= insertBatchRows || batchSize+len(encoded)+1 > insertBatchBytes) {
			if err := flush(); err != nil && firstErr == nil {
				firstErr = err
			}
		}
		batch = append(batch, prepared)
		batchSize += len(encoded) + 1
		if len(encoded)+1 > insertBatchBytes {
			if err := flush(); err != nil && firstErr == nil {
				firstErr = err
			}
		}
	}
	if err := flush(); err != nil && firstErr == nil {
		firstErr = err
	}
	summary, statusErr := m.Status()
	if statusErr != nil {
		return summary, statusErr
	}
	return summary, firstErr
}

func (m *Manager) Verify() (Summary, string, int64, int64, error) {
	items, err := m.sources("status IN ('planned','failed','verified')")
	if err != nil {
		return Summary{}, "", 0, 0, err
	}
	firstErr := m.verifySources(items)
	codec, compressed, uncompressed, codecErr := m.compression()
	if codecErr != nil && firstErr == nil {
		firstErr = codecErr
	}
	if codecErr == nil && !strings.Contains(strings.ToUpper(codec), "ZSTD(3)") && firstErr == nil {
		firstErr = fmt.Errorf("content codec is not explicit ZSTD(3): %q", codec)
	}
	summary, statusErr := m.Status()
	if statusErr != nil {
		return summary, codec, compressed, uncompressed, statusErr
	}
	return summary, codec, compressed, uncompressed, firstErr
}

func (m *Manager) verifySources(items []source) error {
	var firstErr error
	for start := 0; start < len(items); start += insertBatchRows {
		end := start + insertBatchRows
		if end > len(items) {
			end = len(items)
		}
		group := items[start:end]
		actual, err := m.queryArtifacts(pathsOf(group))
		if err != nil {
			for _, item := range group {
				_ = m.fail(item.Path, "ClickHouse verification query failed: "+err.Error())
			}
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		for _, item := range group {
			row, ok := actual[item.Path]
			if !ok || !matchesSource(item, row) {
				_ = m.fail(item.Path, "ClickHouse archive row missing or content hash/metadata mismatch")
				if firstErr == nil {
					firstErr = fmt.Errorf("archive verification failed for %s", item.Path)
				}
				continue
			}
			if item.Status != "verified" {
				if err := m.markVerified(item, row); err != nil && firstErr == nil {
					firstErr = err
				}
			}
		}
	}
	return firstErr
}

func (m *Manager) PrepareRetire() (string, Summary, error) {
	var already int64
	if err := m.db.QueryRow(`SELECT count() FROM archive_sources WHERE retire_batch<>'' AND status='verified'`).Scan(&already); err != nil {
		return "", Summary{}, err
	}
	if already != 0 {
		return "", Summary{}, fmt.Errorf("retirement batch already exists with %d selected files", already)
	}
	items, err := m.sources("status='verified' AND retire_batch=''")
	if err != nil {
		return "", Summary{}, err
	}
	items = visibleRetirementItems(items)
	if len(items) == 0 {
		return "", Summary{}, errors.New("no verified source files are ready for retirement")
	}
	_ = m.verifySources(items)
	codec, _, _, err := m.compression()
	if err != nil {
		return "", Summary{}, fmt.Errorf("ClickHouse compression verification failed: %w", err)
	}
	if !strings.Contains(strings.ToUpper(codec), "ZSTD(3)") {
		return "", Summary{}, fmt.Errorf("content codec is not explicit ZSTD(3): %q", codec)
	}
	items, err = m.sources("status='verified' AND retire_batch=''")
	if err != nil {
		return "", Summary{}, err
	}
	items = visibleRetirementItems(items)
	if len(items) == 0 {
		return "", Summary{}, errors.New("no verified source files are ready for retirement")
	}
	for _, item := range items {
		if err := validateArchivePath(item.Path); err != nil {
			return "", Summary{}, err
		}
	}
	h := sha256.New()
	var bytes int64
	for _, item := range items {
		_, _ = io.WriteString(h, item.Path+"\x00"+item.SHA256+"\n")
		bytes += item.Size
	}
	batchID := hex.EncodeToString(h.Sum(nil))
	tx, err := m.db.Begin()
	if err != nil {
		return "", Summary{}, err
	}
	for _, item := range items {
		result, err := tx.Exec(`UPDATE archive_sources SET retire_batch=? WHERE path=? AND status='verified' AND retire_batch=''`, batchID, item.Path)
		if err != nil {
			_ = tx.Rollback()
			return "", Summary{}, err
		}
		updated, err := result.RowsAffected()
		if err != nil || updated != 1 {
			_ = tx.Rollback()
			if err != nil {
				return "", Summary{}, err
			}
			return "", Summary{}, fmt.Errorf("retirement selection changed while freezing %s", item.Path)
		}
	}
	if err := tx.Commit(); err != nil {
		return "", Summary{}, err
	}
	summary, err := m.Status()
	summary.RetireReady = int64(len(items))
	summary.Bytes = bytes
	return batchID, summary, err
}

func (m *Manager) CancelRetirementPreview(batchID string) (Summary, error) {
	if len(batchID) != 64 {
		return Summary{}, errors.New("cancel-retire requires the exact 64-character preview id")
	}
	items, err := m.sources("retire_batch=" + quoteSQLite(batchID))
	if err != nil {
		return Summary{}, err
	}
	if len(items) == 0 || selectionDigest(items) != batchID {
		return Summary{}, errors.New("retirement selection is empty or changed after preview")
	}
	for _, item := range items {
		if item.Status != "verified" {
			return Summary{}, fmt.Errorf("cannot cancel retirement selection containing %s status for %s", item.Status, item.Path)
		}
	}
	tx, err := m.db.Begin()
	if err != nil {
		return Summary{}, err
	}
	result, err := tx.Exec(`UPDATE archive_sources SET retire_batch='' WHERE retire_batch=? AND status='verified'`, batchID)
	if err != nil {
		_ = tx.Rollback()
		return Summary{}, err
	}
	updated, err := result.RowsAffected()
	if err != nil || updated != int64(len(items)) {
		_ = tx.Rollback()
		if err != nil {
			return Summary{}, err
		}
		return Summary{}, errors.New("retirement selection changed while canceling preview")
	}
	if err := tx.Commit(); err != nil {
		return Summary{}, err
	}
	return m.Status()
}

func (m *Manager) Retire(batchID string) (Summary, error) {
	if len(batchID) != 64 {
		return Summary{}, errors.New("retire requires the exact 64-character preview id")
	}
	items, err := m.sources("retire_batch=" + quoteSQLite(batchID))
	if err != nil {
		return Summary{}, err
	}
	if len(items) == 0 {
		return Summary{}, errors.New("retirement preview has no verified files")
	}
	if selectionDigest(items) != batchID {
		return Summary{}, errors.New("retirement selection changed after preview")
	}
	for _, item := range items {
		if hasHiddenPathComponent(item.Path) {
			return Summary{}, fmt.Errorf("refusing retirement selection containing hidden path %s", item.Path)
		}
	}
	var firstErr error
	for _, item := range items {
		if item.Status != "verified" {
			continue
		}
		archiveRows, err := m.queryArtifacts([]string{item.Path})
		row, ok := archiveRows[item.Path]
		if err != nil || !ok || !matchesSource(item, row) {
			if err == nil {
				err = errors.New("ClickHouse archive row missing or content hash/metadata mismatch")
			}
			_ = m.fail(item.Path, err.Error())
			if firstErr == nil {
				firstErr = fmt.Errorf("ClickHouse verification failed for %s: %w", item.Path, err)
			}
			continue
		}
		if err := validateArchivePath(item.Path); err != nil {
			_ = m.fail(item.Path, err.Error())
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		current, digest, err := fingerprint(item.Path)
		if errors.Is(err, os.ErrNotExist) {
			if err := m.markRetired(item.Path); err != nil && firstErr == nil {
				firstErr = err
			}
			continue
		} else if err != nil || digest != item.SHA256 || current.device != item.Device ||
			current.inode != item.Inode || current.size != item.Size || current.mtimeNS != item.MTimeNS {
			if err == nil {
				err = errors.New("source hash changed after archive verification")
			}
			_ = m.fail(item.Path, err.Error())
			if firstErr == nil {
				firstErr = fmt.Errorf("retire refused for %s: %w", item.Path, err)
			}
			continue
		}
		if err := os.Remove(item.Path); err != nil {
			_ = m.fail(item.Path, err.Error())
			if firstErr == nil {
				firstErr = fmt.Errorf("remove %s: %w", item.Path, err)
			}
			continue
		}
		if err := m.markRetired(item.Path); err != nil && firstErr == nil {
			firstErr = err
		}
	}
	summary, statusErr := m.Status()
	if statusErr != nil {
		return summary, statusErr
	}
	return summary, firstErr
}

func (m *Manager) RetirementPreview(batchID string) ([]RetireItem, error) {
	if len(batchID) != 64 {
		return nil, errors.New("retirement preview requires the exact 64-character batch id")
	}
	items, err := m.sources("retire_batch=" + quoteSQLite(batchID) + " AND status='verified'")
	if err != nil {
		return nil, err
	}
	if len(items) == 0 || selectionDigest(items) != batchID {
		return nil, errors.New("retirement selection is empty or changed after preview")
	}
	preview := make([]RetireItem, 0, len(items))
	for _, item := range items {
		if hasHiddenPathComponent(item.Path) {
			return nil, fmt.Errorf("refusing retirement preview containing hidden path %s", item.Path)
		}
		if err := validateArchivePath(item.Path); err != nil {
			return nil, err
		}
		preview = append(preview, RetireItem{Path: item.Path, Size: item.Size, SHA256: item.SHA256})
	}
	return preview, nil
}

func (m *Manager) Status() (Summary, error) {
	var out Summary
	err := m.db.QueryRow(`SELECT
		coalesce(sum(CASE WHEN status='planned' THEN 1 ELSE 0 END),0),
		coalesce(sum(CASE WHEN status='verified' THEN 1 ELSE 0 END),0),
		coalesce(sum(CASE WHEN status='retired' THEN 1 ELSE 0 END),0),
		coalesce(sum(CASE WHEN status='failed' THEN 1 ELSE 0 END),0),
		coalesce(sum(CASE WHEN status<>'retired' THEN size ELSE 0 END),0),
		coalesce(sum(CASE WHEN retire_batch<>'' THEN 1 ELSE 0 END),0)
		FROM archive_sources`).Scan(&out.Planned, &out.Archived, &out.Retired, &out.Failed, &out.Bytes, &out.RetireReady)
	return out, err
}

func (m *Manager) sources(where string) ([]source, error) {
	rows, err := m.db.Query(`SELECT path,device,inode,size,mtime_ns,source_sha256,archive_version,
		content_sha256,content_size,redactions,status FROM archive_sources WHERE ` + where + ` ORDER BY path`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []source
	for rows.Next() {
		var item source
		if err := rows.Scan(&item.Path, &item.Device, &item.Inode, &item.Size, &item.MTimeNS,
			&item.SHA256, &item.Version, &item.ContentSHA, &item.ContentLen, &item.Redacted, &item.Status); err != nil {
			return nil, err
		}
		out = append(out, item)
	}
	return out, rows.Err()
}

func (m *Manager) prepare(item source) (artifact, error) {
	if err := validateArchivePath(item.Path); err != nil {
		return artifact{}, err
	}
	before, err := os.Lstat(item.Path)
	if err != nil {
		return artifact{}, err
	}
	if !before.Mode().IsRegular() || before.Mode()&os.ModeSymlink != 0 {
		return artifact{}, errors.New("archive source is not a regular file")
	}
	data, err := os.ReadFile(item.Path)
	if err != nil {
		return artifact{}, err
	}
	after, err := os.Lstat(item.Path)
	if err != nil {
		return artifact{}, err
	}
	identity := fileIdentity(after)
	digest := sha256.Sum256(data)
	if identity.device != item.Device || identity.inode != item.Inode || identity.size != item.Size ||
		identity.mtimeNS != item.MTimeNS || hex.EncodeToString(digest[:]) != item.SHA256 ||
		!sameIdentity(before, after) {
		return artifact{}, errors.New("source changed after archive plan")
	}
	encoding := "utf-8"
	content := string(data)
	redactions := 0
	if !utf8.Valid(data) {
		encoding = "base64"
		content = base64.StdEncoding.EncodeToString(data)
	} else {
		content, redactions = redactSensitiveText(content)
	}
	contentHash := sha256.Sum256([]byte(content))
	redacted := uint8(0)
	if redactions > 0 {
		redacted = 1
	}
	return artifact{
		Path:          item.Path,
		Extension:     strings.ToLower(filepath.Ext(item.Path)),
		SourceSize:    item.Size,
		SourceMTimeNS: item.MTimeNS,
		SourceSHA256:  item.SHA256,
		ContentSize:   int64(len(content)),
		ContentSHA256: hex.EncodeToString(contentHash[:]),
		Encoding:      encoding,
		Redacted:      redacted,
		Redactions:    int64(redactions),
		Content:       content,
		ArchiveVer:    uint64(item.Version),
	}, nil
}

func (m *Manager) insertAndVerify(batch []artifact) error {
	paths := make([]string, 0, len(batch))
	var body strings.Builder
	for _, item := range batch {
		encoded, err := json.Marshal(item)
		if err != nil {
			return err
		}
		body.Write(encoded)
		body.WriteByte('\n')
		paths = append(paths, item.Path)
	}
	if err := m.ch.Insert("INSERT INTO "+archiveTable+" FORMAT JSONEachRow", body.String()); err != nil {
		return err
	}
	rows, err := m.queryArtifacts(paths)
	if err != nil {
		for _, item := range batch {
			_ = m.fail(item.Path, "ClickHouse archive verification query failed: "+err.Error())
		}
		return err
	}
	var firstErr error
	for _, item := range batch {
		row, ok := rows[item.Path]
		if !ok || !matchesArtifact(item, row) {
			err := fmt.Errorf("ClickHouse did not verify archived bytes for %s", item.Path)
			_ = m.fail(item.Path, err.Error())
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		if err := m.markVerified(sourceFromArtifact(item), row); err != nil && firstErr == nil {
			firstErr = err
		}
	}
	return firstErr
}

func (m *Manager) queryArtifacts(paths []string) (map[string]map[string]any, error) {
	if len(paths) == 0 {
		return map[string]map[string]any{}, nil
	}
	quoted := make([]string, 0, len(paths))
	for _, path := range paths {
		quoted = append(quoted, quoteClickHouse(path))
	}
	query := `SELECT path,toString(source_size) AS source_size,source_sha256,toString(source_mtime_ns) AS source_mtime_ns,
		toString(content_size) AS content_size,content_sha256,encoding,toString(redacted) AS redacted,
		toString(redactions) AS redactions,toString(archive_version) AS archive_version,
		lower(hex(SHA256(content))) AS actual_content_sha256
		FROM ` + archiveTable + ` FINAL WHERE path IN (` + strings.Join(quoted, ",") + ") FORMAT JSONEachRow"
	rows, err := m.ch.Query(query)
	if err != nil {
		return nil, err
	}
	out := make(map[string]map[string]any, len(rows))
	for _, row := range rows {
		out[stringValue(row["path"])] = row
	}
	return out, nil
}

func matchesArtifact(item artifact, row map[string]any) bool {
	return stringValue(row["source_sha256"]) == item.SourceSHA256 &&
		stringValue(row["content_sha256"]) == item.ContentSHA256 &&
		stringValue(row["actual_content_sha256"]) == item.ContentSHA256 &&
		intValue(row["source_size"]) == item.SourceSize &&
		intValue(row["source_mtime_ns"]) == item.SourceMTimeNS &&
		intValue(row["content_size"]) == item.ContentSize &&
		stringValue(row["encoding"]) == item.Encoding &&
		intValue(row["redacted"]) == int64(item.Redacted) &&
		intValue(row["redactions"]) == item.Redactions &&
		uint64(intValue(row["archive_version"])) == item.ArchiveVer
}

func matchesSource(item source, row map[string]any) bool {
	return stringValue(row["source_sha256"]) == item.SHA256 &&
		intValue(row["source_size"]) == item.Size &&
		intValue(row["source_mtime_ns"]) == item.MTimeNS &&
		stringValue(row["content_sha256"]) == item.ContentSHA &&
		stringValue(row["actual_content_sha256"]) == item.ContentSHA &&
		intValue(row["content_size"]) == item.ContentLen &&
		intValue(row["redactions"]) == item.Redacted &&
		uint64(intValue(row["archive_version"])) == uint64(item.Version)
}

func (m *Manager) compression() (string, int64, int64, error) {
	codecRows, err := m.ch.Query(`SELECT compression_codec FROM system.columns WHERE database=currentDatabase()
		AND table='media_text_artifacts' AND name='content' FORMAT JSONEachRow`)
	if err != nil {
		return "", 0, 0, err
	}
	if len(codecRows) != 1 {
		return "", 0, 0, fmt.Errorf("expected one ClickHouse content codec, found %d", len(codecRows))
	}
	codec := stringValue(codecRows[0]["compression_codec"])
	rows, err := m.ch.Query(`SELECT sum(data_compressed_bytes) AS compressed,
		sum(data_uncompressed_bytes) AS uncompressed FROM system.parts_columns
		WHERE database=currentDatabase() AND table='media_text_artifacts' AND column='content' AND active FORMAT JSONEachRow`)
	if err != nil {
		return codec, 0, 0, err
	}
	if len(rows) == 0 {
		return codec, 0, 0, nil
	}
	return codec, intValue(rows[0]["compressed"]), intValue(rows[0]["uncompressed"]), nil
}

func (m *Manager) markVerified(item source, row map[string]any) error {
	_, err := m.db.Exec(`UPDATE archive_sources SET content_sha256=?,content_size=?,redactions=?,
		status='verified',last_error='',updated_at=? WHERE path=? AND source_sha256=? AND archive_version=?`,
		stringValue(row["content_sha256"]), intValue(row["content_size"]), intValue(row["redactions"]),
		time.Now().UTC().Format(time.RFC3339Nano), item.Path, item.SHA256, item.Version)
	return err
}

func (m *Manager) markRetired(path string) error {
	_, err := m.db.Exec(`UPDATE archive_sources SET status='retired',last_error='',updated_at=? WHERE path=? AND status='verified'`,
		time.Now().UTC().Format(time.RFC3339Nano), path)
	return err
}

func (m *Manager) fail(path, message string) error {
	_, err := m.db.Exec(`UPDATE archive_sources SET status='failed',last_error=?,updated_at=? WHERE path=?`,
		message, time.Now().UTC().Format(time.RFC3339Nano), path)
	return err
}

func (m *Manager) collectTextArtifacts(roots []string) ([]string, error) {
	return collectTextArtifacts(roots)
}

type identity struct {
	device  int64
	inode   int64
	size    int64
	mtimeNS int64
}

func fileIdentity(info os.FileInfo) identity {
	out := identity{size: info.Size(), mtimeNS: info.ModTime().UnixNano()}
	if stat, ok := info.Sys().(*syscall.Stat_t); ok {
		out.device = int64(stat.Dev)
		out.inode = int64(stat.Ino)
	}
	return out
}

func sameIdentity(a, b os.FileInfo) bool {
	left, right := fileIdentity(a), fileIdentity(b)
	return left == right && a.Mode() == b.Mode()
}

func fingerprint(path string) (identity, string, error) {
	before, err := os.Lstat(path)
	if err != nil {
		return identity{}, "", err
	}
	if !before.Mode().IsRegular() || before.Mode()&os.ModeSymlink != 0 {
		return identity{}, "", errors.New("source is not a regular file")
	}
	f, err := os.Open(path)
	if err != nil {
		return identity{}, "", err
	}
	h := sha256.New()
	_, copyErr := io.Copy(h, f)
	closeErr := f.Close()
	if copyErr != nil {
		return identity{}, "", copyErr
	}
	if closeErr != nil {
		return identity{}, "", closeErr
	}
	after, err := os.Lstat(path)
	if err != nil {
		return identity{}, "", err
	}
	if !sameIdentity(before, after) {
		return identity{}, "", errors.New("source changed while hashing")
	}
	return fileIdentity(after), hex.EncodeToString(h.Sum(nil)), nil
}

func collectTextArtifacts(roots []string) ([]string, error) {
	seen := make(map[string]struct{})
	for _, root := range roots {
		absolute, err := filepath.Abs(root)
		if err != nil {
			return nil, err
		}
		info, err := os.Lstat(absolute)
		if err != nil {
			return nil, err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("archive root must not be a symlink: %s", absolute)
		}
		if info.Mode().IsRegular() {
			if isTextArtifact(absolute) {
				seen[absolute] = struct{}{}
			}
			continue
		}
		if !info.IsDir() {
			return nil, fmt.Errorf("archive root is not a regular file or directory: %s", absolute)
		}
		err = filepath.WalkDir(absolute, func(path string, entry os.DirEntry, walkErr error) error {
			if walkErr != nil {
				return walkErr
			}
			if entry.Type()&os.ModeSymlink != 0 {
				if entry.IsDir() {
					return filepath.SkipDir
				}
				return nil
			}
			if entry.Type().IsRegular() && isTextArtifact(path) {
				seen[path] = struct{}{}
			}
			return nil
		})
		if err != nil {
			return nil, err
		}
	}
	paths := make([]string, 0, len(seen))
	for path := range seen {
		paths = append(paths, path)
	}
	sort.Strings(paths)
	return paths, nil
}

func isTextArtifact(path string) bool {
	extension := strings.ToLower(filepath.Ext(path))
	return extension == ".tsv" || extension == ".log"
}

func visibleRetirementItems(items []source) []source {
	visible := make([]source, 0, len(items))
	for _, item := range items {
		if !hasHiddenPathComponent(item.Path) {
			visible = append(visible, item)
		}
	}
	return visible
}

func hasHiddenPathComponent(path string) bool {
	for _, component := range strings.Split(filepath.Clean(path), string(filepath.Separator)) {
		if strings.HasPrefix(component, ".") {
			return true
		}
	}
	return false
}

func validateArchivePath(path string) error {
	if !filepath.IsAbs(path) || !isTextArtifact(path) {
		return fmt.Errorf("refusing non-absolute or non-TSV/log path: %s", path)
	}
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("refusing non-regular archive source: %s", path)
	}
	return nil
}

func sourceFromArtifact(item artifact) source {
	return source{Path: item.Path, Size: item.SourceSize, MTimeNS: item.SourceMTimeNS,
		SHA256: item.SourceSHA256, Version: int64(item.ArchiveVer), ContentSHA: item.ContentSHA256,
		ContentLen: item.ContentSize, Redacted: item.Redactions}
}

func pathsOf(items []source) []string {
	paths := make([]string, 0, len(items))
	for _, item := range items {
		paths = append(paths, item.Path)
	}
	return paths
}

func selectionDigest(items []source) string {
	h := sha256.New()
	for _, item := range items {
		_, _ = io.WriteString(h, item.Path+"\x00"+item.SHA256+"\n")
	}
	return hex.EncodeToString(h.Sum(nil))
}

func quoteClickHouse(value string) string { return "'" + strings.ReplaceAll(value, "'", "''") + "'" }
func quoteSQLite(value string) string     { return "'" + strings.ReplaceAll(value, "'", "''") + "'" }

func stringValue(value any) string {
	if value == nil {
		return ""
	}
	return fmt.Sprint(value)
}

func intValue(value any) int64 {
	switch typed := value.(type) {
	case int64:
		return typed
	case int:
		return int64(typed)
	case uint64:
		return int64(typed)
	case float64:
		return int64(typed)
	case json.Number:
		parsed, _ := typed.Int64()
		return parsed
	case string:
		parsed, _ := strconv.ParseInt(typed, 10, 64)
		return parsed
	default:
		return 0
	}
}

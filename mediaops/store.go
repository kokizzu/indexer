package mediaops

import (
	"database/sql"
	_ "embed"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "modernc.org/sqlite"
)

//go:embed schema.sql
var schema string

const timeLayout = time.RFC3339Nano

type Store struct {
	db *sql.DB
}

type Run struct {
	ID          string    `json:"id"`
	Task        string    `json:"task"`
	Status      string    `json:"status"`
	Phase       string    `json:"phase"`
	CurrentItem string    `json:"currentItem"`
	Activity    string    `json:"activity"`
	LastError   string    `json:"lastError,omitempty"`
	StartedAt   time.Time `json:"startedAt"`
	UpdatedAt   time.Time `json:"updatedAt"`
	Total       int       `json:"total"`
	Pending     int       `json:"pending"`
	Running     int       `json:"running"`
	Moved       int       `json:"moved"`
	Deleted     int       `json:"deleted"`
	Held        int       `json:"held"`
	Failed      int       `json:"failed"`
}

type PlanItem struct {
	ID               string       `json:"id"`
	Title            string       `json:"title"`
	State            string       `json:"state"`
	SourcePath       string       `json:"sourcePath"`
	DestinationPath  string       `json:"destinationPath"`
	DestinationScope string       `json:"destinationScope"`
	Category         string       `json:"category"`
	SizeBytes        int64        `json:"sizeBytes"`
	Reason           string       `json:"reason"`
	Error            string       `json:"error,omitempty"`
	CleanupPaths     []string     `json:"-"`
	PathChanges      []PathChange `json:"-"`
	MergeCount       int          `json:"-"`
	UpdatedAt        time.Time    `json:"updatedAt"`
}

type PathChange struct {
	SourcePath       string
	DestinationPath  string
	DestinationScope string
}

type Move struct {
	RunID            string `json:"runId"`
	ItemID           string `json:"itemId"`
	SourcePath       string `json:"sourcePath"`
	DestinationPath  string `json:"destinationPath"`
	DestinationScope string `json:"destinationScope"`
	ChangeIndex      int    `json:"-"`
}

type Delete struct {
	RunID      string `json:"runId"`
	ItemID     string `json:"itemId"`
	SourcePath string `json:"sourcePath"`
}

type Snapshot struct {
	Run         Run        `json:"run"`
	Items       []PlanItem `json:"items"`
	PendingSync int        `json:"pendingIndexSync"`
	SyncError   string     `json:"syncError,omitempty"`
}

func Open(path string) (*Store, error) {
	if path == "" {
		return nil, errors.New("media ops database path is empty")
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o750); err != nil {
		return nil, fmt.Errorf("create media ops state directory: %w", err)
	}
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return nil, fmt.Errorf("open media ops database: %w", err)
	}
	db.SetMaxOpenConns(1)
	for _, statement := range []string{"PRAGMA journal_mode=WAL", "PRAGMA busy_timeout=5000", "PRAGMA foreign_keys=ON", schema} {
		if _, err := db.Exec(statement); err != nil {
			_ = db.Close()
			return nil, fmt.Errorf("initialize media ops database: %w", err)
		}
	}
	if err := ensureRunColumns(db); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("migrate media ops database: %w", err)
	}
	if err := ensureDestinationScopeColumns(db); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("migrate media ops destination scopes: %w", err)
	}
	if _, err := db.Exec(`UPDATE media_ops_runs SET status='interrupted', phase='interrupted', current_item='', activity='Indexer restarted during this run', last_error='Run interrupted by Indexer restart', updated_at=? WHERE status='running'`, time.Now().UTC().Format(timeLayout)); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("recover interrupted media ops run: %w", err)
	}
	if _, err := db.Exec(`UPDATE media_ops_items SET state='pending', error='Run interrupted by Indexer restart', updated_at=? WHERE state='running'`, time.Now().UTC().Format(timeLayout)); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("recover interrupted media ops items: %w", err)
	}
	return &Store{db: db}, nil
}

func ensureDestinationScopeColumns(db *sql.DB) error {
	for _, table := range []string{"media_ops_items", "media_ops_moves"} {
		rows, err := db.Query(`PRAGMA table_info(` + table + `)`)
		if err != nil {
			return err
		}
		found := false
		for rows.Next() {
			var cid, notNull, primaryKey int
			var name, dataType string
			var defaultValue any
			if err := rows.Scan(&cid, &name, &dataType, &notNull, &defaultValue, &primaryKey); err != nil {
				_ = rows.Close()
				return err
			}
			found = found || name == "destination_scope"
		}
		if err := rows.Close(); err != nil {
			return err
		}
		if found {
			continue
		}
		if _, err := db.Exec(`ALTER TABLE ` + table + ` ADD COLUMN destination_scope TEXT NOT NULL DEFAULT ''`); err != nil {
			return err
		}
	}
	return nil
}

func ensureRunColumns(db *sql.DB) error {
	rows, err := db.Query(`PRAGMA table_info(media_ops_runs)`)
	if err != nil {
		return err
	}
	columns := map[string]bool{}
	for rows.Next() {
		var cid int
		var name, dataType string
		var notNull, primaryKey int
		var defaultValue any
		if err := rows.Scan(&cid, &name, &dataType, &notNull, &defaultValue, &primaryKey); err != nil {
			_ = rows.Close()
			return err
		}
		columns[name] = true
	}
	if err := rows.Close(); err != nil {
		return err
	}
	for name, declaration := range map[string]string{
		"phase":        "TEXT NOT NULL DEFAULT ''",
		"current_item": "TEXT NOT NULL DEFAULT ''",
		"activity":     "TEXT NOT NULL DEFAULT ''",
		"last_error":   "TEXT NOT NULL DEFAULT ''",
	} {
		if columns[name] {
			continue
		}
		if _, err := db.Exec(`ALTER TABLE media_ops_runs ADD COLUMN ` + name + ` ` + declaration); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) Close() error { return s.db.Close() }

func (s *Store) UpsertPlan(run Run, items []PlanItem) error {
	if run.ID == "" || run.Task == "" {
		return errors.New("run id and task are required")
	}
	now := time.Now().UTC().Format(timeLayout)
	if run.Status == "" {
		run.Status = "running"
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err := tx.Exec(`INSERT INTO media_ops_runs(id, task, status, phase, current_item, activity, last_error, started_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET task=excluded.task, status=excluded.status, phase=excluded.phase,
 current_item=excluded.current_item, activity=excluded.activity, last_error=excluded.last_error, updated_at=excluded.updated_at`, run.ID, run.Task, run.Status, run.Phase, run.CurrentItem, run.Activity, run.LastError, now, now); err != nil {
		return err
	}
	for _, item := range items {
		if item.ID == "" || item.State == "" {
			return errors.New("plan item id and state are required")
		}
		if _, err := tx.Exec(`INSERT INTO media_ops_items(run_id, item_id, title, state, source_path, destination_path, destination_scope, category, size_bytes, reason, error, created_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id, item_id) DO UPDATE SET
 title=excluded.title, source_path=excluded.source_path, destination_path=excluded.destination_path,
 destination_scope=excluded.destination_scope,
 category=excluded.category, size_bytes=excluded.size_bytes, reason=excluded.reason,
 state=CASE WHEN media_ops_items.state IN ('moved','deleted','done') THEN media_ops_items.state ELSE excluded.state END,
 updated_at=excluded.updated_at`, run.ID, item.ID, item.Title, item.State, item.SourcePath, item.DestinationPath, item.DestinationScope, item.Category, item.SizeBytes, item.Reason, item.Error, now, now); err != nil {
			return err
		}
	}
	return tx.Commit()
}

func (s *Store) StartRun(run Run) error {
	if run.ID == "" || run.Task == "" {
		return errors.New("run id and task are required")
	}
	if run.Status == "" {
		run.Status = "running"
	}
	if run.Phase == "" {
		run.Phase = "planning"
	}
	now := time.Now().UTC().Format(timeLayout)
	_, err := s.db.Exec(`INSERT INTO media_ops_runs(id, task, status, phase, current_item, activity, last_error, started_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)`, run.ID, run.Task, run.Status, run.Phase, run.CurrentItem, run.Activity, run.LastError, now, now)
	return err
}

func (s *Store) UpdateRun(runID string, run Run) error {
	now := time.Now().UTC().Format(timeLayout)
	result, err := s.db.Exec(`UPDATE media_ops_runs SET status=?, phase=?, current_item=?, activity=?, last_error=?, updated_at=? WHERE id=?`,
		run.Status, run.Phase, run.CurrentItem, run.Activity, run.LastError, now, runID)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count == 0 {
		return fmt.Errorf("media ops run not found: %s", runID)
	}
	return nil
}

func (s *Store) UpdateItem(runID, itemID, state, reason, itemError string) error {
	now := time.Now().UTC().Format(timeLayout)
	result, err := s.db.Exec(`UPDATE media_ops_items SET state=?, reason=CASE WHEN ?='' THEN reason ELSE ? END,
error=?, updated_at=? WHERE run_id=? AND item_id=?`, state, reason, reason, itemError, now, runID, itemID)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count == 0 {
		return fmt.Errorf("media ops item not found: %s/%s", runID, itemID)
	}
	_, err = s.db.Exec(`UPDATE media_ops_runs SET updated_at=? WHERE id=?`, now, runID)
	return err
}

func (s *Store) RecordMove(runID, itemID, source, destination string) error {
	return s.RecordMoveScoped(runID, itemID, source, destination, "")
}

func (s *Store) RecordMoveScoped(runID, itemID, source, destination, destinationScope string) error {
	if source == "" || destination == "" {
		return errors.New("source and destination are required")
	}
	destinationScope = cleanDestinationScope(destinationScope)
	now := time.Now().UTC().Format(timeLayout)
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if destinationScope == "" {
		if err := tx.QueryRow(`SELECT destination_scope FROM media_ops_items WHERE run_id=? AND item_id=?`, runID, itemID).Scan(&destinationScope); err != nil {
			return err
		}
	}
	result, err := tx.Exec(`UPDATE media_ops_items SET state='moved', source_path=?, destination_path=?, error='', updated_at=? WHERE run_id=? AND item_id=?`, source, destination, now, runID, itemID)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count == 0 {
		return fmt.Errorf("media ops item not found: %s/%s", runID, itemID)
	}
	if _, err := tx.Exec(`UPDATE media_ops_items SET destination_scope=? WHERE run_id=? AND item_id=?`, destinationScope, runID, itemID); err != nil {
		return err
	}
	if _, err := tx.Exec(`INSERT INTO media_ops_moves(run_id, item_id, source_path, destination_path, destination_scope, indexed, created_at)
VALUES(?, ?, ?, ?, ?, 0, ?) ON CONFLICT(run_id, item_id) DO UPDATE SET source_path=excluded.source_path, destination_path=excluded.destination_path, destination_scope=excluded.destination_scope, indexed=0`, runID, itemID, source, destination, destinationScope, now); err != nil {
		return err
	}
	_, err = tx.Exec(`UPDATE media_ops_runs SET updated_at=? WHERE id=?`, now, runID)
	if err != nil {
		return err
	}
	return tx.Commit()
}

func cleanDestinationScope(path string) string {
	if strings.TrimSpace(path) == "" {
		return ""
	}
	path = filepath.Clean(path)
	if path == "." || path == string(filepath.Separator) {
		return ""
	}
	return path
}

func (s *Store) RecordDelete(runID, itemID, source string) error {
	return s.RecordDeleteAndPathChanges(runID, itemID, source, nil)
}

func (s *Store) RecordDeleteAndPathChanges(runID, itemID, source string, changes []PathChange) error {
	if source == "" {
		return errors.New("delete source is required")
	}
	for _, change := range changes {
		if strings.TrimSpace(change.SourcePath) == "" {
			return errors.New("path change source is required")
		}
		scope := strings.TrimSpace(change.DestinationScope)
		if scope == "" {
			if strings.TrimSpace(change.DestinationPath) == "" {
				scope = filepath.Dir(filepath.Clean(change.SourcePath))
			} else {
				scope = filepath.Dir(filepath.Clean(change.DestinationPath))
			}
		}
		if !filepath.IsAbs(scope) || filepath.Clean(scope) == string(filepath.Separator) {
			return errors.New("path change destination scope must be a non-root absolute path")
		}
	}
	now := time.Now().UTC().Format(timeLayout)
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	result, err := tx.Exec(`UPDATE media_ops_items SET state='deleted', source_path=?, error='', updated_at=? WHERE run_id=? AND item_id=?`, source, now, runID, itemID)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count == 0 {
		return fmt.Errorf("media ops item not found: %s/%s", runID, itemID)
	}
	if _, err := tx.Exec(`INSERT INTO media_ops_deletes(run_id, item_id, source_path, indexed, created_at) VALUES(?, ?, ?, 0, ?)
ON CONFLICT(run_id, item_id) DO UPDATE SET source_path=excluded.source_path, indexed=0`, runID, itemID, source, now); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM media_ops_path_changes WHERE run_id=? AND item_id=?`, runID, itemID); err != nil {
		return err
	}
	for index, change := range changes {
		scope := strings.TrimSpace(change.DestinationScope)
		if scope == "" {
			if strings.TrimSpace(change.DestinationPath) == "" {
				scope = filepath.Dir(filepath.Clean(change.SourcePath))
			} else {
				scope = filepath.Dir(filepath.Clean(change.DestinationPath))
			}
		}
		destination := strings.TrimSpace(change.DestinationPath)
		if destination != "" {
			destination = filepath.Clean(destination)
		}
		if _, err := tx.Exec(`INSERT INTO media_ops_path_changes(run_id, item_id, change_index, source_path, destination_path, destination_scope, indexed, created_at)
VALUES(?, ?, ?, ?, ?, ?, 0, ?) ON CONFLICT(run_id, item_id, change_index) DO UPDATE SET
 source_path=excluded.source_path, destination_path=excluded.destination_path, destination_scope=excluded.destination_scope,
 indexed=0, created_at=excluded.created_at`, runID, itemID, index+1, filepath.Clean(change.SourcePath), destination, filepath.Clean(scope), now); err != nil {
			return err
		}
	}
	if _, err := tx.Exec(`UPDATE media_ops_runs SET updated_at=? WHERE id=?`, now, runID); err != nil {
		return err
	}
	return tx.Commit()
}

func (s *Store) PendingMoves(limit int) ([]Move, error) {
	if limit < 1 || limit > 10000 {
		limit = 500
	}
	rows, err := s.db.Query(`SELECT run_id, item_id, source_path, destination_path, destination_scope FROM media_ops_moves WHERE indexed=0 ORDER BY created_at LIMIT ?`, limit)
	if err != nil {
		return nil, err
	}
	moves := make([]Move, 0)
	for rows.Next() {
		var move Move
		if err := rows.Scan(&move.RunID, &move.ItemID, &move.SourcePath, &move.DestinationPath, &move.DestinationScope); err != nil {
			return nil, err
		}
		moves = append(moves, move)
	}
	if err := rows.Err(); err != nil {
		_ = rows.Close()
		return nil, err
	}
	if err := rows.Close(); err != nil {
		return nil, err
	}
	remaining := limit - len(moves)
	if remaining < 1 {
		return moves, nil
	}
	rows, err = s.db.Query(`SELECT run_id, item_id, change_index, source_path, destination_path, destination_scope FROM media_ops_path_changes WHERE indexed=0 ORDER BY created_at, change_index LIMIT ?`, remaining)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var move Move
		if err := rows.Scan(&move.RunID, &move.ItemID, &move.ChangeIndex, &move.SourcePath, &move.DestinationPath, &move.DestinationScope); err != nil {
			return nil, err
		}
		moves = append(moves, move)
	}
	return moves, rows.Err()
}

func (s *Store) MarkMovesIndexed(moves []Move) error {
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for _, move := range moves {
		var err error
		if move.ChangeIndex > 0 {
			_, err = tx.Exec(`UPDATE media_ops_path_changes SET indexed=1 WHERE run_id=? AND item_id=? AND change_index=?`, move.RunID, move.ItemID, move.ChangeIndex)
		} else {
			_, err = tx.Exec(`UPDATE media_ops_moves SET indexed=1 WHERE run_id=? AND item_id=?`, move.RunID, move.ItemID)
		}
		if err != nil {
			return err
		}
	}
	return tx.Commit()
}

func (s *Store) PendingDeletes(limit int) ([]Delete, error) {
	if limit < 1 || limit > 10000 {
		limit = 500
	}
	rows, err := s.db.Query(`SELECT run_id, item_id, source_path FROM media_ops_deletes WHERE indexed=0 ORDER BY created_at LIMIT ?`, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	deletes := make([]Delete, 0)
	for rows.Next() {
		var item Delete
		if err := rows.Scan(&item.RunID, &item.ItemID, &item.SourcePath); err != nil {
			return nil, err
		}
		deletes = append(deletes, item)
	}
	return deletes, rows.Err()
}

func (s *Store) MarkDeletesIndexed(deletes []Delete) error {
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for _, item := range deletes {
		if _, err := tx.Exec(`UPDATE media_ops_deletes SET indexed=1 WHERE run_id=? AND item_id=?`, item.RunID, item.ItemID); err != nil {
			return err
		}
	}
	return tx.Commit()
}

func (s *Store) Snapshot() (Snapshot, error) {
	var out Snapshot
	var started, updated string
	err := s.db.QueryRow(`SELECT id, task, status, phase, current_item, activity, last_error, started_at, updated_at FROM media_ops_runs ORDER BY updated_at DESC LIMIT 1`).Scan(&out.Run.ID, &out.Run.Task, &out.Run.Status, &out.Run.Phase, &out.Run.CurrentItem, &out.Run.Activity, &out.Run.LastError, &started, &updated)
	if errors.Is(err, sql.ErrNoRows) {
		out.Items = []PlanItem{}
		return out, nil
	}
	if err != nil {
		return out, err
	}
	out.Run.StartedAt, _ = time.Parse(timeLayout, started)
	out.Run.UpdatedAt, _ = time.Parse(timeLayout, updated)
	if err := s.db.QueryRow(`SELECT COUNT(*), COALESCE(SUM(state='pending'),0), COALESCE(SUM(state='running'),0), COALESCE(SUM(state='moved'),0), COALESCE(SUM(state='deleted'),0), COALESCE(SUM(state='held'),0), COALESCE(SUM(state='failed'),0) FROM media_ops_items WHERE run_id=?`, out.Run.ID).Scan(&out.Run.Total, &out.Run.Pending, &out.Run.Running, &out.Run.Moved, &out.Run.Deleted, &out.Run.Held, &out.Run.Failed); err != nil {
		return out, err
	}
	if err := s.db.QueryRow(`SELECT (SELECT COUNT(*) FROM media_ops_moves WHERE indexed=0) + (SELECT COUNT(*) FROM media_ops_path_changes WHERE indexed=0) + (SELECT COUNT(*) FROM media_ops_deletes WHERE indexed=0)`).Scan(&out.PendingSync); err != nil {
		return out, err
	}
	rows, err := s.db.Query(`SELECT item_id, title, state, source_path, destination_path, destination_scope, category, size_bytes, reason, error, updated_at
FROM media_ops_items WHERE run_id=? ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'pending' THEN 1 WHEN 'failed' THEN 2 WHEN 'held' THEN 3 ELSE 4 END, updated_at DESC LIMIT 250`, out.Run.ID)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	out.Items = make([]PlanItem, 0)
	for rows.Next() {
		var item PlanItem
		var itemUpdated string
		if err := rows.Scan(&item.ID, &item.Title, &item.State, &item.SourcePath, &item.DestinationPath, &item.DestinationScope, &item.Category, &item.SizeBytes, &item.Reason, &item.Error, &itemUpdated); err != nil {
			return out, err
		}
		item.UpdatedAt, _ = time.Parse(timeLayout, itemUpdated)
		out.Items = append(out.Items, item)
	}
	return out, rows.Err()
}

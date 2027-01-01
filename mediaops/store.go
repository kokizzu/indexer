package mediaops

import (
	"bytes"
	"compress/zlib"
	"crypto/sha256"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"modernc.org/sqlite"
	sqlite3 "modernc.org/sqlite/lib"
)

//go:embed schema.sql
var schema string

//go:embed integrity_priority.sql
var integrityPrioritySchema string

//go:embed integrity_alias.sql
var integrityAliasSchema string

const timeLayout = time.RFC3339Nano
const runSelectColumns = "id, task, queue_name, priority, status, phase, current_item, activity, last_error, started_at, claimed_at, finished_at, updated_at, replan_requested"

type Store struct {
	db *sql.DB
}

type Run struct {
	ID              string    `json:"id"`
	Task            string    `json:"task"`
	QueueName       string    `json:"queueName"`
	Priority        int       `json:"priority"`
	Status          string    `json:"status"`
	Phase           string    `json:"phase"`
	CurrentItem     string    `json:"currentItem"`
	Activity        string    `json:"activity"`
	LastError       string    `json:"lastError,omitempty"`
	ReplanRequested bool      `json:"replanRequested"`
	StartedAt       time.Time `json:"startedAt"`
	ClaimedAt       time.Time `json:"claimedAt,omitempty"`
	FinishedAt      time.Time `json:"finishedAt,omitempty"`
	UpdatedAt       time.Time `json:"updatedAt"`
	Total           int       `json:"total"`
	Pending         int       `json:"pending"`
	Running         int       `json:"running"`
	Moved           int       `json:"moved"`
	Deleted         int       `json:"deleted"`
	Verified        int       `json:"verified"`
	Held            int       `json:"held"`
	Failed          int       `json:"failed"`
	Superseded      int       `json:"superseded"`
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
	FileModifiedAt   int64        `json:"fileModifiedAt"`
	Reason           string       `json:"reason"`
	Error            string       `json:"error,omitempty"`
	Action           string       `json:"-"`
	CleanupPaths     []string     `json:"-"`
	PathChanges      []PathChange `json:"-"`
	Payload          []byte       `json:"-"`
	MergeCount       int          `json:"-"`
	UpdatedAt        time.Time    `json:"updatedAt"`
	Activity         string       `json:"activity,omitempty"`
	ElapsedMS        int64        `json:"elapsedMs"`
	MediaSeconds     float64      `json:"mediaSeconds"`
	FFmpegSpeedX     float64      `json:"ffmpegSpeedX"`
	StartedAt        time.Time    `json:"startedAt,omitempty"`
	FinishedAt       time.Time    `json:"finishedAt,omitempty"`
}

type RunStep struct {
	ID          int64     `json:"id"`
	Sequence    int       `json:"sequence"`
	Phase       string    `json:"phase"`
	Status      string    `json:"status"`
	CurrentItem string    `json:"currentItem"`
	Activity    string    `json:"activity"`
	LastError   string    `json:"lastError,omitempty"`
	StartedAt   time.Time `json:"startedAt"`
	UpdatedAt   time.Time `json:"updatedAt"`
	FinishedAt  time.Time `json:"finishedAt,omitempty"`
	ElapsedMS   int64     `json:"elapsedMs"`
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

type FollowUpSummary struct {
	Scope  string `json:"scope,omitempty"`
	Lane   string `json:"lane"`
	State  string `json:"state"`
	Reason string `json:"reason"`
	Scopes int    `json:"scopes"`
}

type Snapshot struct {
	FollowUps   []FollowUpSummary `json:"followUps"`
	Run         Run               `json:"run"`
	Runs        []Run             `json:"runs"`
	Queues      []QueueStatus     `json:"queues"`
	Items       []PlanItem        `json:"items"`
	Steps       []RunStep         `json:"steps"`
	PendingSync int               `json:"pendingIndexSync"`
	SyncError   string            `json:"syncError,omitempty"`
	Message     string            `json:"message,omitempty"`
}

type QueueStatus struct {
	Paused                  bool    `json:"paused"`
	Name                    string  `json:"name"`
	Queued                  int     `json:"queued"`
	Running                 int     `json:"running"`
	Completed               int     `json:"completed"`
	Partial                 int     `json:"partial"`
	Failed                  int     `json:"failed"`
	Interrupted             int     `json:"interrupted"`
	CurrentItems            int     `json:"currentItems"`
	WaitingItems            int     `json:"waitingItems"`
	OldestWaitMS            int64   `json:"oldestWaitMs"`
	LongestActiveMS         int64   `json:"longestActiveMs"`
	LifetimeItems           int64   `json:"lifetimeItems"`
	FinishedItems           int64   `json:"finishedItems"`
	Past24Items             int64   `json:"past24Items"`
	TimingSamples           int64   `json:"timingSamples"`
	MinElapsedMS            int64   `json:"minElapsedMs"`
	MedianElapsedMS         int64   `json:"medianElapsedMs"`
	AverageElapsedMS        float64 `json:"averageElapsedMs"`
	MaxElapsedMS            int64   `json:"maxElapsedMs"`
	CurrentItem             string  `json:"currentItem"`
	CurrentActivity         string  `json:"currentActivity"`
	CurrentFFmpegSpeedX     float64 `json:"currentFFmpegSpeedX"`
	CurrentMediaSeconds     float64 `json:"currentMediaSeconds"`
	CurrentMoveMiBPerSecond float64 `json:"currentMoveMiBPerSecond"`
	LastMoveMiBPerSecond    float64 `json:"lastMoveMiBPerSecond"`
}

// Open initializes the service owner and recovers abandoned work on startup.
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
	for _, statement := range []string{"PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL", "PRAGMA busy_timeout=5000", "PRAGMA foreign_keys=ON", schema, integrityPrioritySchema, integrityAliasSchema} {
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
	if err := ensureItemColumns(db); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("migrate media ops item columns: %w", err)
	}
	now := time.Now().UTC().Format(timeLayout)
	if _, err := db.Exec(`UPDATE media_ops_runs SET status='interrupted', phase='interrupted', current_item='', activity='Indexer restarted during this run', last_error='Run interrupted by Indexer restart', updated_at=? WHERE status='running'`, now); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("recover interrupted media ops run: %w", err)
	}
	if _, err := db.Exec(`UPDATE media_ops_run_steps SET status='interrupted', finished_at=?, updated_at=?,
elapsed_ms=MAX(0, CAST((julianday(?) - julianday(started_at)) * 86400000 AS INTEGER))
WHERE finished_at='' AND run_id IN (SELECT id FROM media_ops_runs WHERE status='interrupted')`, now, now, now); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("recover interrupted media ops steps: %w", err)
	}
	if _, err := db.Exec(`UPDATE media_ops_items SET state='pending', error='Run interrupted by Indexer restart', updated_at=? WHERE state='running'`, time.Now().UTC().Format(timeLayout)); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("recover interrupted media ops items: %w", err)
	}
	return &Store{db: db}, nil
}

func ensureItemColumns(db *sql.DB) error {
	rows, err := db.Query(`PRAGMA table_info(media_ops_items)`)
	if err != nil {
		return err
	}
	columns := map[string]bool{}
	for rows.Next() {
		var cid, notNull, primaryKey int
		var name, dataType string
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
		"file_modified_at":  "INTEGER NOT NULL DEFAULT 0",
		"payload_zlib":      "BLOB NOT NULL DEFAULT X''",
		"payload_sha256":    "TEXT NOT NULL DEFAULT ''",
		"queue_name":        "TEXT NOT NULL DEFAULT ''",
		"activity":          "TEXT NOT NULL DEFAULT ''",
		"active_started_at": "TEXT NOT NULL DEFAULT ''",
		"finished_at":       "TEXT NOT NULL DEFAULT ''",
		"elapsed_ms":        "INTEGER NOT NULL DEFAULT 0",
		"media_seconds":     "REAL NOT NULL DEFAULT 0",
		"speed_x":           "REAL NOT NULL DEFAULT 0",
	} {
		if columns[name] {
			continue
		}
		if _, err := db.Exec(`ALTER TABLE media_ops_items ADD COLUMN ` + name + ` ` + declaration); err != nil {
			return err
		}
	}
	for _, statement := range []string{
		`UPDATE media_ops_items SET queue_name=COALESCE((SELECT queue_name FROM media_ops_runs WHERE id=media_ops_items.run_id), 'default') WHERE queue_name=''`,
		`UPDATE media_ops_items AS i SET queue_name=r.queue_name FROM media_ops_runs AS r
WHERE i.run_id=r.id AND i.queue_name='default' AND r.queue_name NOT IN ('','default')`,
		`UPDATE media_ops_items SET finished_at=updated_at WHERE finished_at='' AND state IN ('moved','deleted','done','verified','held','failed','superseded')`,
		`CREATE INDEX IF NOT EXISTS media_ops_items_queue_state ON media_ops_items(queue_name, state)`,
		`CREATE INDEX IF NOT EXISTS media_ops_items_queue_finished ON media_ops_items(queue_name, finished_at)`,
		`CREATE INDEX IF NOT EXISTS media_ops_items_queue_elapsed ON media_ops_items(queue_name, elapsed_ms)`,
	} {
		if _, err := db.Exec(statement); err != nil {
			return err
		}
	}
	return nil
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
		"phase":            "TEXT NOT NULL DEFAULT ''",
		"current_item":     "TEXT NOT NULL DEFAULT ''",
		"activity":         "TEXT NOT NULL DEFAULT ''",
		"last_error":       "TEXT NOT NULL DEFAULT ''",
		"queue_name":       "TEXT NOT NULL DEFAULT 'default'",
		"priority":         "INTEGER NOT NULL DEFAULT 0",
		"claimed_at":       "TEXT NOT NULL DEFAULT ''",
		"finished_at":      "TEXT NOT NULL DEFAULT ''",
		"replan_requested": "INTEGER NOT NULL DEFAULT 0",
	} {
		if columns[name] {
			continue
		}
		if _, err := db.Exec(`ALTER TABLE media_ops_runs ADD COLUMN ` + name + ` ` + declaration); err != nil {
			return err
		}
	}
	_, err = db.Exec(`CREATE INDEX IF NOT EXISTS media_ops_runs_queue ON media_ops_runs(queue_name, status, priority DESC, started_at, id)`)
	return err
}

func (s *Store) Close() error { return s.db.Close() }

func recordRunStepTx(tx *sql.Tx, run Run, now string) error {
	if run.ID == "" || run.Phase == "" {
		return nil
	}
	terminal := run.Status == "completed" || run.Status == "partial" || run.Status == "failed" || run.Status == "interrupted"
	var stepID int64
	var activePhase, startedAt string
	err := tx.QueryRow(`SELECT id, phase, started_at FROM media_ops_run_steps
WHERE run_id=? AND finished_at='' ORDER BY sequence DESC LIMIT 1`, run.ID).Scan(&stepID, &activePhase, &startedAt)
	hasActive := err == nil
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	if hasActive && (activePhase != run.Phase || terminal) {
		status := "completed"
		if terminal {
			status = run.Status
		}
		if _, err := tx.Exec(`UPDATE media_ops_run_steps SET status=?, updated_at=?, finished_at=?, elapsed_ms=? WHERE id=?`, status, now, now, elapsedRunStepMS(startedAt, now), stepID); err != nil {
			return err
		}
		hasActive = false
	}
	if terminal {
		return nil
	}
	if hasActive {
		_, err := tx.Exec(`UPDATE media_ops_run_steps SET status=?, current_item=?, activity=?, last_error=CASE WHEN ?='' THEN last_error ELSE ? END, updated_at=?, elapsed_ms=? WHERE id=?`, run.Status, run.CurrentItem, run.Activity, run.LastError, run.LastError, now, elapsedRunStepMS(startedAt, now), stepID)
		return err
	}
	var sequence int
	if err := tx.QueryRow(`SELECT COALESCE(MAX(sequence), 0) + 1 FROM media_ops_run_steps WHERE run_id=?`, run.ID).Scan(&sequence); err != nil {
		return err
	}
	_, err = tx.Exec(`INSERT INTO media_ops_run_steps(run_id, sequence, phase, status, current_item, activity, last_error, started_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)`, run.ID, sequence, run.Phase, run.Status, run.CurrentItem, run.Activity, run.LastError, now, now)
	return err
}

func elapsedRunStepMS(startedAt, endedAt string) int64 {
	start, startErr := time.Parse(timeLayout, startedAt)
	end, endErr := time.Parse(timeLayout, endedAt)
	if startErr != nil || endErr != nil || end.Before(start) {
		return 0
	}
	return end.Sub(start).Milliseconds()
}

func (s *Store) UpsertPlan(run Run, items []PlanItem) error {
	if run.ID == "" || run.Task == "" {
		return errors.New("run id and task are required")
	}
	run.QueueName = normalizeQueueName(run.QueueName)
	now := time.Now().UTC().Format(timeLayout)
	if run.Status == "" {
		run.Status = "running"
	}
	claimedAt := ""
	if run.Status == "running" {
		claimedAt = now
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	// Streamed plan fragments may omit the lane. Use the durable run's lane,
	// not the normalized default of the fragment, for every child item.
	err = tx.QueryRow(`INSERT INTO media_ops_runs(id, task, queue_name, priority, status, phase, current_item, activity, last_error, started_at, claimed_at, finished_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET task=excluded.task, status=excluded.status, phase=excluded.phase,
	 current_item=excluded.current_item, activity=excluded.activity, last_error=excluded.last_error, updated_at=excluded.updated_at
RETURNING queue_name`,
		run.ID, run.Task, run.QueueName, run.Priority, run.Status, run.Phase, run.CurrentItem, run.Activity, run.LastError, now, claimedAt, "", now).Scan(&run.QueueName)
	if err != nil {
		return err
	}
	for _, item := range items {
		if item.ID == "" || item.State == "" {
			return errors.New("plan item id and state are required")
		}
		if err := insertPlanItem(tx, run.ID, run.QueueName, item, now); err != nil {
			return err
		}
	}
	if err := recordRunStepTx(tx, run, now); err != nil {
		return err
	}
	return tx.Commit()
}

func insertPlanItem(tx *sql.Tx, runID, queueName string, item PlanItem, now string) error {
	if item.ID == "" || item.State == "" {
		return errors.New("plan item id and state are required")
	}
	payloadZlib, payloadSHA256, err := compressPlanItemPayload(item.Payload)
	if err != nil {
		return fmt.Errorf("compress payload for media ops item %s/%s: %w", runID, item.ID, err)
	}
	finishedAt := ""
	if isTerminalItemState(item.State) {
		finishedAt = now
	}
	_, err = tx.Exec(`INSERT INTO media_ops_items(run_id, item_id, title, state, source_path, destination_path, destination_scope, category, size_bytes, file_modified_at, payload_zlib, payload_sha256, queue_name, activity, finished_at, reason, error, created_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, X''), ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id, item_id) DO UPDATE SET
 title=excluded.title, source_path=excluded.source_path, destination_path=excluded.destination_path,
 destination_scope=excluded.destination_scope,
 category=excluded.category, size_bytes=excluded.size_bytes, file_modified_at=excluded.file_modified_at, reason=excluded.reason,
 payload_zlib=CASE WHEN length(excluded.payload_zlib)>0 THEN excluded.payload_zlib ELSE media_ops_items.payload_zlib END,
 payload_sha256=CASE WHEN length(excluded.payload_zlib)>0 THEN excluded.payload_sha256 ELSE media_ops_items.payload_sha256 END,
 queue_name=excluded.queue_name,
 activity=CASE WHEN media_ops_items.state='running' THEN media_ops_items.activity ELSE excluded.activity END,
 state=CASE WHEN media_ops_items.state IN ('moved','deleted','done','verified','superseded') THEN media_ops_items.state ELSE excluded.state END,
 finished_at=CASE WHEN media_ops_items.state IN ('moved','deleted','done','verified','superseded') THEN media_ops_items.finished_at ELSE excluded.finished_at END,
	 updated_at=excluded.updated_at`, runID, item.ID, item.Title, item.State, item.SourcePath, item.DestinationPath, item.DestinationScope, item.Category, item.SizeBytes, item.FileModifiedAt, payloadZlib, payloadSHA256, queueName, item.Activity, finishedAt, item.Reason, item.Error, now, now)
	return err
}

func compressPlanItemPayload(payload []byte) ([]byte, string, error) {
	if len(payload) == 0 {
		return nil, "", nil
	}
	var compressed bytes.Buffer
	writer := zlib.NewWriter(&compressed)
	if _, err := writer.Write(payload); err != nil {
		_ = writer.Close()
		return nil, "", err
	}
	if err := writer.Close(); err != nil {
		return nil, "", err
	}
	digest := sha256.Sum256(payload)
	return compressed.Bytes(), hex.EncodeToString(digest[:]), nil
}

func decompressPlanItemPayload(compressed []byte, checksum string) ([]byte, error) {
	if len(compressed) == 0 {
		if checksum != "" {
			return nil, errors.New("checksum exists without compressed payload")
		}
		return nil, nil
	}
	want, err := hex.DecodeString(checksum)
	if err != nil || len(want) != sha256.Size {
		return nil, errors.New("payload checksum is missing or malformed")
	}
	reader, err := zlib.NewReader(bytes.NewReader(compressed))
	if err != nil {
		return nil, fmt.Errorf("open compressed payload: %w", err)
	}
	payload, readErr := io.ReadAll(reader)
	closeErr := reader.Close()
	if readErr != nil {
		return nil, fmt.Errorf("read compressed payload: %w", readErr)
	}
	if closeErr != nil {
		return nil, fmt.Errorf("close compressed payload: %w", closeErr)
	}
	got := sha256.Sum256(payload)
	if !bytes.Equal(got[:], want) {
		return nil, errors.New("payload SHA-256 checksum mismatch")
	}
	return payload, nil
}

func isTerminalItemState(state string) bool {
	switch state {
	case "moved", "deleted", "done", "verified", "held", "failed", "superseded":
		return true
	default:
		return false
	}
}

func (s *Store) StartRun(run Run) error {
	if run.ID == "" || run.Task == "" {
		return errors.New("run id and task are required")
	}
	run.QueueName = normalizeQueueName(run.QueueName)
	if run.Status == "" {
		run.Status = "running"
	}
	if run.Phase == "" {
		run.Phase = "planning"
	}
	now := time.Now().UTC().Format(timeLayout)
	claimedAt := ""
	if run.Status == "running" {
		claimedAt = now
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err := tx.Exec(`INSERT INTO media_ops_runs(id, task, queue_name, priority, status, phase, current_item, activity, last_error, started_at, claimed_at, finished_at, updated_at)
		VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)`, run.ID, run.Task, run.QueueName, run.Priority, run.Status, run.Phase, run.CurrentItem, run.Activity, run.LastError, now, claimedAt, now); err != nil {
		return err
	}
	if err := recordRunStepTx(tx, run, now); err != nil {
		return err
	}
	return tx.Commit()
}

func normalizeQueueName(queueName string) string {
	queueName = strings.TrimSpace(queueName)
	if queueName == "" {
		return "default"
	}
	return queueName
}

func (s *Store) EnqueueRunUnique(run Run) (Run, bool, error) {
	if run.ID == "" || run.Task == "" {
		return Run{}, false, errors.New("run id and task are required")
	}
	run.QueueName = normalizeQueueName(run.QueueName)
	run.Status = "queued"
	run.Phase = "queued"
	if run.Activity == "" {
		run.Activity = "Waiting for a worker"
	}
	now := time.Now().UTC().Format(timeLayout)
	tx, err := s.db.Begin()
	if err != nil {
		return Run{}, false, err
	}
	defer tx.Rollback()
	existing, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+`
FROM media_ops_runs WHERE queue_name=? AND task=? AND status IN ('queued','running') ORDER BY started_at, id LIMIT 1`, run.QueueName, run.Task))
	if err == nil {
		if err := tx.Commit(); err != nil {
			return Run{}, false, err
		}
		return existing, false, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return Run{}, false, err
	}
	_, err = tx.Exec(`INSERT INTO media_ops_runs(id, task, queue_name, priority, status, phase, current_item, activity, last_error, started_at, claimed_at, finished_at, updated_at)
VALUES(?, ?, ?, ?, 'queued', 'queued', '', ?, '', ?, '', '', ?)`, run.ID, run.Task, run.QueueName, run.Priority, run.Activity, now, now)
	if err != nil {
		return Run{}, false, err
	}
	if err := recordRunStepTx(tx, run, now); err != nil {
		return Run{}, false, err
	}
	if err := tx.Commit(); err != nil {
		return Run{}, false, err
	}
	run.StartedAt, run.UpdatedAt = mustParseTime(now), mustParseTime(now)
	return run, true, nil
}

func (s *Store) EnqueueRunWithItemsUnique(run Run, items []PlanItem) (Run, bool, error) {
	if run.ID == "" || run.Task == "" {
		return Run{}, false, errors.New("run id and task are required")
	}
	run.QueueName = normalizeQueueName(run.QueueName)
	run.Status = "queued"
	run.Phase = "queued"
	if run.Activity == "" {
		run.Activity = "Waiting for a worker"
	}
	now := time.Now().UTC().Format(timeLayout)
	tx, err := s.db.Begin()
	if err != nil {
		return Run{}, false, err
	}
	defer tx.Rollback()
	if run.Task == "arrival-decode" && strings.HasPrefix(run.QueueName, "arrival-check-") {
		// Arrival runs are exact selections. Reject the whole selection if
		// any file is already claimed, not unrelated work on the same disk.
		for _, item := range items {
			existing, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+`
FROM media_ops_runs r WHERE r.status IN ('queued','running','interrupted')
AND EXISTS (SELECT 1 FROM media_ops_items i WHERE i.run_id=r.id AND i.item_id=?
AND i.state IN ('pending','running')) LIMIT 1`, item.ID))
			if err == nil {
				return existing, false, nil
			}
			if !errors.Is(err, sql.ErrNoRows) {
				return Run{}, false, err
			}
		}
	} else {
		existing, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+`
FROM media_ops_runs WHERE queue_name=? AND task=? AND status IN ('queued','running') ORDER BY started_at, id LIMIT 1`, run.QueueName, run.Task))
		if err == nil {
			return existing, false, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return Run{}, false, err
		}
	}
	if _, err := tx.Exec(`INSERT INTO media_ops_runs(id, task, queue_name, priority, status, phase, current_item, activity, last_error, started_at, claimed_at, finished_at, updated_at)
VALUES(?, ?, ?, ?, 'queued', 'queued', '', ?, '', ?, '', '', ?)`, run.ID, run.Task, run.QueueName, run.Priority, run.Activity, now, now); err != nil {
		return Run{}, false, err
	}
	for _, item := range items {
		if err := insertPlanItem(tx, run.ID, run.QueueName, item, now); err != nil {
			return Run{}, false, err
		}
	}
	if err := recordRunStepTx(tx, run, now); err != nil {
		return Run{}, false, err
	}
	if err := tx.Commit(); err != nil {
		return Run{}, false, err
	}
	run.StartedAt, run.UpdatedAt = mustParseTime(now), mustParseTime(now)
	return run, true, nil
}

func (s *Store) ResumeInterruptedRun(queueName, task string) (Run, bool, error) {
	queueName = normalizeQueueName(queueName)
	task = strings.TrimSpace(task)
	if task == "" {
		return Run{}, false, errors.New("task is required")
	}
	tx, err := s.db.Begin()
	if err != nil {
		return Run{}, false, err
	}
	defer tx.Rollback()
	active, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+`
FROM media_ops_runs WHERE queue_name=? AND task=? AND status IN ('queued','running') ORDER BY started_at, id LIMIT 1`, queueName, task))
	if err == nil {
		if err := tx.Commit(); err != nil {
			return Run{}, false, err
		}
		return active, false, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return Run{}, false, err
	}
	interrupted, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+`
FROM media_ops_runs WHERE queue_name=? AND task=? AND status='interrupted' ORDER BY updated_at DESC, id LIMIT 1`, queueName, task))
	if errors.Is(err, sql.ErrNoRows) {
		if err := tx.Commit(); err != nil {
			return Run{}, false, err
		}
		return Run{}, false, nil
	}
	if err != nil {
		return Run{}, false, err
	}
	now := time.Now().UTC().Format(timeLayout)
	activity := "Resuming pending media checks after Indexer restart"
	if _, err := tx.Exec(`UPDATE media_ops_runs SET status='queued', phase='queued', current_item='', activity=?, last_error='', finished_at='', updated_at=? WHERE id=?`, activity, now, interrupted.ID); err != nil {
		return Run{}, false, err
	}
	if _, err := tx.Exec(`UPDATE media_ops_items SET state='pending', error='Resumed after Indexer restart', updated_at=? WHERE run_id=? AND state='running'`, now, interrupted.ID); err != nil {
		return Run{}, false, err
	}
	interrupted.Status, interrupted.Phase, interrupted.CurrentItem = "queued", "queued", ""
	interrupted.Activity, interrupted.LastError = activity, ""
	if err := recordRunStepTx(tx, interrupted, now); err != nil {
		return Run{}, false, err
	}
	if err := tx.Commit(); err != nil {
		return Run{}, false, err
	}
	interrupted.Activity, interrupted.LastError, interrupted.FinishedAt, interrupted.UpdatedAt = activity, "", time.Time{}, mustParseTime(now)
	return interrupted, true, nil
}

func (s *Store) RequeueInterruptedRun(queueName, task, runID string) (Run, bool, error) {
	queueName = normalizeQueueName(queueName)
	task = strings.TrimSpace(task)
	if task == "" || strings.TrimSpace(runID) == "" {
		return Run{}, false, errors.New("task and recovery run id are required")
	}
	tx, err := s.db.Begin()
	if err != nil {
		return Run{}, false, err
	}
	defer tx.Rollback()
	active, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+`
FROM media_ops_runs WHERE queue_name=? AND task=? AND status IN ('queued','running') ORDER BY started_at, id LIMIT 1`, queueName, task))
	if err == nil {
		if err := tx.Commit(); err != nil {
			return Run{}, false, err
		}
		return active, false, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return Run{}, false, err
	}

	var interruptedID string
	err = tx.QueryRow(`SELECT id FROM media_ops_runs
WHERE task=? AND status='interrupted' AND last_error='Run interrupted by Indexer restart'
AND queue_name IN (?, 'default') ORDER BY updated_at DESC, id LIMIT 1`, task, queueName).Scan(&interruptedID)
	if errors.Is(err, sql.ErrNoRows) {
		if err := tx.Commit(); err != nil {
			return Run{}, false, err
		}
		return Run{}, false, nil
	}
	if err != nil {
		return Run{}, false, err
	}
	now := time.Now().UTC().Format(timeLayout)
	queued := Run{
		ID: runID, Task: task, QueueName: queueName, Status: "queued", Phase: "queued",
		Activity:  "Restart recovery queued; refreshing live state before applying",
		StartedAt: mustParseTime(now), UpdatedAt: mustParseTime(now),
	}
	if _, err := tx.Exec(`INSERT INTO media_ops_runs(id, task, queue_name, priority, status, phase, current_item, activity, last_error, started_at, claimed_at, finished_at, updated_at)
VALUES(?, ?, ?, ?, 'queued', 'queued', '', ?, '', ?, '', '', ?)`, queued.ID, queued.Task, queued.QueueName, queued.Priority, queued.Activity, now, now); err != nil {
		return Run{}, false, err
	}
	if _, err := tx.Exec(`UPDATE media_ops_runs SET last_error=?, updated_at=? WHERE id=?`, "Run interrupted by Indexer restart; recovery queued as "+runID, now, interruptedID); err != nil {
		return Run{}, false, err
	}
	if err := recordRunStepTx(tx, queued, now); err != nil {
		return Run{}, false, err
	}
	if err := tx.Commit(); err != nil {
		return Run{}, false, err
	}
	return queued, true, nil
}

func (s *Store) ClaimNextRun(queueName string) (Run, bool, error) {
	queueName = normalizeQueueName(queueName)
	tx, err := s.db.Begin()
	if err != nil {
		return Run{}, false, err
	}
	defer tx.Rollback()
	var runID string
	err = tx.QueryRow(`SELECT id FROM media_ops_runs WHERE queue_name=? AND status='queued'
ORDER BY priority DESC, started_at, id LIMIT 1`, queueName).Scan(&runID)
	if errors.Is(err, sql.ErrNoRows) {
		return Run{}, false, nil
	}
	if err != nil {
		return Run{}, false, err
	}
	now := time.Now().UTC().Format(timeLayout)
	result, err := tx.Exec(`UPDATE media_ops_runs SET status='running', phase='planning', claimed_at=?, updated_at=? WHERE id=? AND status='queued'`, now, now, runID)
	if err != nil {
		return Run{}, false, err
	}
	changed, err := result.RowsAffected()
	if err != nil {
		return Run{}, false, err
	}
	if changed != 1 {
		return Run{}, false, nil
	}
	run, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+` FROM media_ops_runs WHERE id=?`, runID))
	if err != nil {
		return Run{}, false, err
	}
	if err := recordRunStepTx(tx, run, now); err != nil {
		return Run{}, false, err
	}
	if err := tx.Commit(); err != nil {
		return Run{}, false, err
	}
	return run, true, nil
}

func (s *Store) HasQueuedRuns(queueName string) (bool, error) {
	var exists int
	err := s.db.QueryRow(`SELECT EXISTS(SELECT 1 FROM media_ops_runs WHERE queue_name=? AND status='queued')`, normalizeQueueName(queueName)).Scan(&exists)
	return exists != 0, err
}

func scanRun(row interface{ Scan(...any) error }) (Run, error) {
	var run Run
	var startedAt, claimedAt, finishedAt, updatedAt string
	if err := row.Scan(&run.ID, &run.Task, &run.QueueName, &run.Priority, &run.Status, &run.Phase, &run.CurrentItem, &run.Activity, &run.LastError, &startedAt, &claimedAt, &finishedAt, &updatedAt, &run.ReplanRequested); err != nil {
		return Run{}, err
	}
	run.StartedAt = mustParseTime(startedAt)
	run.ClaimedAt = mustParseTime(claimedAt)
	run.FinishedAt = mustParseTime(finishedAt)
	run.UpdatedAt = mustParseTime(updatedAt)
	return run, nil
}

func mustParseTime(value string) time.Time {
	if value == "" {
		return time.Time{}
	}
	parsed, _ := time.Parse(timeLayout, value)
	return parsed
}

func (s *Store) UpdateRun(runID string, run Run) error {
	return s.updateRun(runID, run, true)
}

func (s *Store) UpdateRunActivity(runID string, run Run) error {
	return s.updateRun(runID, run, false)
}

func (s *Store) updateRun(runID string, run Run, updateLastError bool) error {
	now := time.Now().UTC().Format(timeLayout)
	finishedAt := ""
	switch run.Status {
	case "completed", "partial", "failed", "interrupted":
		finishedAt = now
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	query := `UPDATE media_ops_runs SET status=?, phase=?, current_item=?, activity=?, last_error=?,
finished_at=CASE WHEN ?='' THEN finished_at ELSE ? END, updated_at=? WHERE id=?`
	args := []any{run.Status, run.Phase, run.CurrentItem, run.Activity, run.LastError, finishedAt, finishedAt, now, runID}
	if !updateLastError {
		query = `UPDATE media_ops_runs SET status=?, phase=?, current_item=?, activity=?,
finished_at=CASE WHEN ?='' THEN finished_at ELSE ? END, updated_at=? WHERE id=?`
		args = []any{run.Status, run.Phase, run.CurrentItem, run.Activity, finishedAt, finishedAt, now, runID}
	}
	result, err := tx.Exec(query, args...)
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
	run.ID = runID
	if err := recordRunStepTx(tx, run, now); err != nil {
		return err
	}
	return tx.Commit()
}

func (s *Store) RequestHnimeReplan(runID string) (bool, error) {
	runID = strings.TrimSpace(runID)
	if runID == "" {
		return false, errors.New("Hnime run id is required")
	}
	tx, err := s.db.Begin()
	if err != nil {
		return false, err
	}
	defer tx.Rollback()
	var task, queueName, status string
	var requested bool
	if err := tx.QueryRow(`SELECT task, queue_name, status, replan_requested FROM media_ops_runs WHERE id=?`, runID).Scan(&task, &queueName, &status, &requested); err != nil {
		return false, err
	}
	if task != "hnime-collection-sort" || normalizeQueueName(queueName) != "qbt-sort" {
		return false, errors.New("run is not an Hnime qB sort run")
	}
	if status != "running" {
		return false, fmt.Errorf("Hnime run is not applying: status=%s", status)
	}
	if requested {
		if err := tx.Commit(); err != nil {
			return false, err
		}
		return true, nil
	}
	now := time.Now().UTC().Format(timeLayout)
	result, err := tx.Exec(`UPDATE media_ops_runs SET replan_requested=1, updated_at=? WHERE id=? AND status='running'`, now, runID)
	if err != nil {
		return false, err
	}
	changed, err := result.RowsAffected()
	if err != nil {
		return false, err
	}
	if changed != 1 {
		return false, errors.New("Hnime run changed before replan request was recorded")
	}
	return true, tx.Commit()
}

func (s *Store) HnimeReplanRequested(runID string) (bool, error) {
	var requested bool
	err := s.db.QueryRow(`SELECT replan_requested FROM media_ops_runs WHERE id=? AND task='hnime-collection-sort' AND queue_name='qbt-sort'`, strings.TrimSpace(runID)).Scan(&requested)
	return requested, err
}

func (s *Store) CompleteHnimeReplan(runID, nextRunID string) (bool, int, error) {
	runID, nextRunID = strings.TrimSpace(runID), strings.TrimSpace(nextRunID)
	if runID == "" || nextRunID == "" || runID == nextRunID {
		return false, 0, errors.New("distinct current and next Hnime run ids are required")
	}
	tx, err := s.db.Begin()
	if err != nil {
		return false, 0, err
	}
	defer tx.Rollback()
	run, err := scanRun(tx.QueryRow(`SELECT `+runSelectColumns+` FROM media_ops_runs WHERE id=?`, runID))
	if err != nil {
		return false, 0, err
	}
	if run.Task != "hnime-collection-sort" || run.QueueName != "qbt-sort" || run.Status != "running" {
		return false, 0, errors.New("Hnime run changed before replan could reach its safe boundary")
	}
	if !run.ReplanRequested {
		if err := tx.Commit(); err != nil {
			return false, 0, err
		}
		return false, 0, nil
	}
	var activeItems int
	if err := tx.QueryRow(`SELECT COUNT(*) FROM media_ops_items WHERE run_id=? AND state='running'`, runID).Scan(&activeItems); err != nil {
		return false, 0, err
	}
	if activeItems != 0 {
		return false, 0, fmt.Errorf("cannot replan while %d Hnime item(s) are applying", activeItems)
	}
	now := time.Now().UTC().Format(timeLayout)
	result, err := tx.Exec(`UPDATE media_ops_items SET state='superseded', activity='', finished_at=?, updated_at=?
WHERE run_id=? AND state='pending'`, now, now, runID)
	if err != nil {
		return false, 0, err
	}
	superseded64, err := result.RowsAffected()
	if err != nil {
		return false, 0, err
	}
	superseded := int(superseded64)
	activity := fmt.Sprintf("Replan requested; %d unapplied item(s) superseded and fresh qB/filesystem planning queued", superseded)
	if _, err := tx.Exec(`UPDATE media_ops_runs SET status='partial', phase='replanned', current_item='', activity=?, last_error='', replan_requested=0, finished_at=?, updated_at=? WHERE id=? AND status='running'`, activity, now, now, runID); err != nil {
		return false, 0, err
	}
	run.Status, run.Phase, run.CurrentItem, run.Activity = "partial", "replanned", "", activity
	run.ReplanRequested, run.FinishedAt, run.UpdatedAt = false, mustParseTime(now), mustParseTime(now)
	if err := recordRunStepTx(tx, run, now); err != nil {
		return false, 0, err
	}
	fresh := Run{ID: nextRunID, Task: run.Task, QueueName: run.QueueName, Priority: run.Priority, Status: "queued", Phase: "queued", Activity: "Waiting to rebuild Hnime plan from current qB and filesystem state", StartedAt: mustParseTime(now), UpdatedAt: mustParseTime(now)}
	if _, err := tx.Exec(`INSERT INTO media_ops_runs(id, task, queue_name, priority, status, phase, current_item, activity, last_error, replan_requested, started_at, claimed_at, finished_at, updated_at)
VALUES(?, ?, ?, ?, 'queued', 'queued', '', ?, '', 0, ?, '', '', ?)`, fresh.ID, fresh.Task, fresh.QueueName, fresh.Priority, fresh.Activity, now, now); err != nil {
		return false, 0, fmt.Errorf("enqueue fresh Hnime plan: %w", err)
	}
	if err := recordRunStepTx(tx, fresh, now); err != nil {
		return false, 0, err
	}
	if err := tx.Commit(); err != nil {
		return false, 0, err
	}
	return true, superseded, nil
}

func (s *Store) UpdateItem(runID, itemID, state, reason, itemError string) error {
	return updateItem(s.db, runID, itemID, state, reason, itemError)
}

func updateItem(db interface {
	Exec(string, ...any) (sql.Result, error)
}, runID, itemID, state, reason, itemError string) error {
	now := time.Now().UTC().Format(timeLayout)
	finishedAt := ""
	if isTerminalItemState(state) {
		finishedAt = now
	}
	result, err := db.Exec(`UPDATE media_ops_items SET state=?, reason=CASE WHEN ?='' THEN reason ELSE ? END,
error=?, activity=CASE WHEN ?='running' THEN activity ELSE '' END,
active_started_at=CASE WHEN ?='running' AND active_started_at='' THEN ? ELSE active_started_at END,
finished_at=CASE WHEN ?='' THEN '' ELSE ? END,
elapsed_ms=CASE WHEN ?<>'' AND active_started_at<>'' THEN MAX(0, CAST((julianday(?) - julianday(active_started_at)) * 86400000 AS INTEGER)) ELSE elapsed_ms END,
updated_at=? WHERE run_id=? AND item_id=?`, state, reason, reason, itemError, state,
		state, now, finishedAt, finishedAt, finishedAt, now, now, runID, itemID)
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
	_, err = db.Exec(`UPDATE media_ops_runs SET updated_at=? WHERE id=?`, now, runID)
	return err
}

func (s *Store) UpdateItemProgress(runID, itemID, activity string, mediaSeconds, speedX float64) error {
	err := s.writeItemProgress(runID, itemID, activity, mediaSeconds, speedX)
	// These display lines are superseded by the next sample or the verifier's
	// exit status. A busy UI write must not invalidate a completed receipt.
	var dbErr *sqlite.Error
	if errors.As(err, &dbErr) && dbErr.Code()&0xff == sqlite3.SQLITE_BUSY {
		for _, prefix := range []string{"FULL DECODE PROGRESS ", "FULL DECODE PASS ", "FULL DECODE CACHED ", "FULL DECODE VERIFIED "} {
			if strings.HasPrefix(activity, prefix) {
				return nil
			}
		}
	}
	return err
}

func (s *Store) writeItemProgress(runID, itemID, activity string, mediaSeconds, speedX float64) error {
	now := time.Now().UTC().Format(timeLayout)
	result, err := s.db.Exec(`UPDATE media_ops_items SET activity=?, media_seconds=?, speed_x=?, updated_at=?
WHERE run_id=? AND item_id=? AND state='running'`, activity, mediaSeconds, speedX, now, runID, itemID)
	if err != nil {
		return err
	}
	count, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if count == 0 {
		return fmt.Errorf("running media ops item not found: %s/%s", runID, itemID)
	}
	_, err = s.db.Exec(`UPDATE media_ops_runs SET updated_at=? WHERE id=?`, now, runID)
	return err
}

func (s *Store) RecordMove(runID, itemID, source, destination string) error {
	return s.RecordMoveScoped(runID, itemID, source, destination, "")
}

func (s *Store) MoveStatus(runID, itemID string) (bool, bool, error) {
	var indexed int
	err := s.db.QueryRow(`SELECT indexed FROM media_ops_moves WHERE run_id=? AND item_id=?`, runID, itemID).Scan(&indexed)
	if errors.Is(err, sql.ErrNoRows) {
		return false, false, nil
	}
	if err != nil {
		return false, false, err
	}
	return true, indexed != 0, nil
}

func (s *Store) DeleteStatus(runID, itemID string) (bool, bool, error) {
	var indexed int
	err := s.db.QueryRow(`SELECT indexed FROM media_ops_deletes WHERE run_id=? AND item_id=?`, runID, itemID).Scan(&indexed)
	if errors.Is(err, sql.ErrNoRows) {
		return false, false, nil
	}
	if err != nil {
		return false, false, err
	}
	return true, indexed != 0, nil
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
	result, err := tx.Exec(`UPDATE media_ops_items SET state='moved', source_path=?, destination_path=?, error='', activity='',
finished_at=?, elapsed_ms=CASE WHEN active_started_at<>'' THEN MAX(0, CAST((julianday(?) - julianday(active_started_at)) * 86400000 AS INTEGER)) ELSE elapsed_ms END,
updated_at=? WHERE run_id=? AND item_id=?`, source, destination, now, now, now, runID, itemID)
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
	result, err := tx.Exec(`UPDATE media_ops_items SET state='deleted', source_path=?, error='', activity='', finished_at=?,
elapsed_ms=CASE WHEN active_started_at<>'' THEN MAX(0, CAST((julianday(?) - julianday(active_started_at)) * 86400000 AS INTEGER)) ELSE elapsed_ms END,
updated_at=? WHERE run_id=? AND item_id=?`, source, now, now, now, runID, itemID)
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
	scopes := map[string]bool{}
	for _, move := range moves {
		var scope string
		if move.ChangeIndex > 0 {
			err = tx.QueryRow(`UPDATE media_ops_path_changes SET indexed=1 WHERE run_id=? AND item_id=? AND change_index=?
AND indexed=0 AND source_path=? AND destination_path=? RETURNING destination_scope`,
				move.RunID, move.ItemID, move.ChangeIndex, move.SourcePath, move.DestinationPath).Scan(&scope)
		} else {
			err = tx.QueryRow(`UPDATE media_ops_moves SET indexed=1 WHERE run_id=? AND item_id=?
AND indexed=0 AND source_path=? AND destination_path=? RETURNING destination_scope`,
				move.RunID, move.ItemID, move.SourcePath, move.DestinationPath).Scan(&scope)
		}
		if errors.Is(err, sql.ErrNoRows) {
			continue
		}
		if err != nil {
			return err
		}
		if scope = cleanDestinationScope(scope); filepath.IsAbs(scope) {
			scopes[scope] = true
		}
	}
	// Publish only committed inventory changes. A later merge invalidates older
	// results for that scope, but cannot reopen a policy hold.
	for scope := range scopes {
		if err := scheduleScopeFollowUps(tx, scope); err != nil {
			return err
		}
	}
	return tx.Commit()
}

func scheduleScopeFollowUps(tx *sql.Tx, scope string) error {
	_, err := tx.Exec(`INSERT INTO media_ops_followups(scope,lane,reason,updated_at) VALUES
(?1,'episode-coverage','Awaiting season identity and coverage',?2),
(?1,'english-subtitles','Awaiting subtitle receipt comparison',?2)
ON CONFLICT(scope,lane) DO UPDATE SET generation=generation+1, state='pending',
reason=excluded.reason, updated_at=excluded.updated_at WHERE state NOT IN ('blocked','cancelled')`,
		scope, time.Now().UTC().Format(timeLayout))
	return err
}

// RecordVerifiedDetach leaves the retained file indexed at its original path.
func (s *Store) RecordVerifiedDetach(runID, itemID, reason string) error {
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	var source string
	if err := tx.QueryRow(`SELECT source_path FROM media_ops_items
WHERE run_id=? AND item_id=? AND state='running'`, runID, itemID).Scan(&source); err != nil {
		return err
	}
	scope := cleanDestinationScope(filepath.Dir(source))
	if !filepath.IsAbs(scope) || filepath.Clean(source) != source {
		return errors.New("invalid retained file path")
	}
	if err := updateItem(tx, runID, itemID, "verified", reason, ""); err != nil {
		return err
	}
	if err := scheduleScopeFollowUps(tx, scope); err != nil {
		return err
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

func (s *Store) PendingSyncCount() (int, error) {
	var pending int
	err := s.db.QueryRow(`SELECT
(SELECT COUNT(*) FROM media_ops_moves WHERE indexed=0) +
(SELECT COUNT(*) FROM media_ops_path_changes WHERE indexed=0) +
(SELECT COUNT(*) FROM media_ops_deletes WHERE indexed=0)`).Scan(&pending)
	return pending, err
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
	return s.SnapshotForRun("")
}

func (s *Store) SnapshotForRun(runID string) (Snapshot, error) {
	out := Snapshot{Items: []PlanItem{}, Runs: []Run{}, Queues: []QueueStatus{}, Steps: []RunStep{}}
	query := `SELECT ` + runSelectColumns + `
FROM media_ops_runs ORDER BY updated_at DESC LIMIT 1`
	args := []any{}
	if strings.TrimSpace(runID) != "" {
		query = `SELECT ` + runSelectColumns + `
FROM media_ops_runs WHERE id=?`
		args = append(args, strings.TrimSpace(runID))
	}
	latest, err := scanRun(s.db.QueryRow(query, args...))
	if errors.Is(err, sql.ErrNoRows) {
		err = nil
	} else if err != nil {
		return out, err
	} else {
		out.Run = latest
	}
	rows, err := s.db.Query(`SELECT ` + runSelectColumns + `
FROM media_ops_runs ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, updated_at DESC LIMIT 50`)
	if err != nil {
		return out, err
	}
	for rows.Next() {
		run, scanErr := scanRun(rows)
		if scanErr != nil {
			_ = rows.Close()
			return out, scanErr
		}
		out.Runs = append(out.Runs, run)
	}
	if err := rows.Err(); err != nil {
		_ = rows.Close()
		return out, err
	}
	if err := rows.Close(); err != nil {
		return out, err
	}
	for index := range out.Runs {
		if err := s.populateRunCounts(&out.Runs[index]); err != nil {
			return out, err
		}
	}
	queueRows, err := s.db.Query(`SELECT queue_name,
COALESCE(SUM(status='queued'),0), COALESCE(SUM(status='running'),0),
COALESCE(SUM(status='completed'),0), COALESCE(SUM(status='partial'),0),
COALESCE(SUM(status='failed'),0), COALESCE(SUM(status='interrupted'),0)
FROM media_ops_runs GROUP BY queue_name ORDER BY queue_name`)
	if err != nil {
		return out, err
	}
	for queueRows.Next() {
		var queue QueueStatus
		if err := queueRows.Scan(&queue.Name, &queue.Queued, &queue.Running, &queue.Completed, &queue.Partial, &queue.Failed, &queue.Interrupted); err != nil {
			_ = queueRows.Close()
			return out, err
		}
		out.Queues = append(out.Queues, queue)
	}
	if err := queueRows.Err(); err != nil {
		_ = queueRows.Close()
		return out, err
	}
	if err := queueRows.Close(); err != nil {
		return out, err
	}
	for index := range out.Queues {
		if err := s.populateQueueStats(&out.Queues[index]); err != nil {
			return out, err
		}
	}
	if out.PendingSync, err = s.PendingSyncCount(); err != nil {
		return out, err
	}
	followUps, err := s.db.Query(`SELECT lane,state,reason,COUNT(*),
CASE WHEN state IN ('review','deferred') THEN scope ELSE '' END AS detail_scope
FROM media_ops_followups GROUP BY lane,state,reason,detail_scope ORDER BY lane,state,detail_scope,reason`)
	if err != nil {
		return out, err
	}
	for followUps.Next() {
		var summary FollowUpSummary
		if err := followUps.Scan(&summary.Lane, &summary.State, &summary.Reason, &summary.Scopes, &summary.Scope); err != nil {
			followUps.Close()
			return out, err
		}
		out.FollowUps = append(out.FollowUps, summary)
	}
	followUps.Close()
	if err := followUps.Err(); err != nil {
		return out, err
	}
	if out.Run.ID == "" {
		return out, nil
	}
	if err := s.populateRunCounts(&out.Run); err != nil {
		return out, err
	}
	stepRows, err := s.db.Query(`SELECT id, sequence, phase, status, current_item, activity, last_error,
started_at, updated_at, finished_at,
CASE WHEN finished_at='' THEN MAX(elapsed_ms, CAST((julianday(?) - julianday(started_at)) * 86400000 AS INTEGER)) ELSE elapsed_ms END
FROM media_ops_run_steps WHERE run_id=? ORDER BY sequence DESC LIMIT 100`, time.Now().UTC().Format(timeLayout), out.Run.ID)
	if err != nil {
		return out, err
	}
	for stepRows.Next() {
		var step RunStep
		var startedAt, updatedAt, finishedAt string
		if err := stepRows.Scan(&step.ID, &step.Sequence, &step.Phase, &step.Status, &step.CurrentItem, &step.Activity, &step.LastError, &startedAt, &updatedAt, &finishedAt, &step.ElapsedMS); err != nil {
			_ = stepRows.Close()
			return out, err
		}
		step.StartedAt = mustParseTime(startedAt)
		step.UpdatedAt = mustParseTime(updatedAt)
		step.FinishedAt = mustParseTime(finishedAt)
		out.Steps = append(out.Steps, step)
	}
	if err := stepRows.Err(); err != nil {
		_ = stepRows.Close()
		return out, err
	}
	if err := stepRows.Close(); err != nil {
		return out, err
	}
	for left, right := 0, len(out.Steps)-1; left < right; left, right = left+1, right-1 {
		out.Steps[left], out.Steps[right] = out.Steps[right], out.Steps[left]
	}
	rows, err = s.db.Query(`SELECT item_id, title, state, source_path, destination_path, destination_scope, category, size_bytes, file_modified_at, payload_zlib, payload_sha256, reason, error, updated_at,
activity, elapsed_ms, media_seconds, speed_x, active_started_at, finished_at
FROM media_ops_items WHERE run_id=? ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'pending' THEN 1 WHEN 'failed' THEN 2 WHEN 'held' THEN 3 ELSE 4 END, updated_at DESC LIMIT 1000`, out.Run.ID)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	out.Items = make([]PlanItem, 0)
	for rows.Next() {
		var item PlanItem
		var itemUpdated, startedAt, finishedAt, payloadSHA256 string
		var payloadZlib []byte
		if err := rows.Scan(&item.ID, &item.Title, &item.State, &item.SourcePath, &item.DestinationPath, &item.DestinationScope, &item.Category, &item.SizeBytes, &item.FileModifiedAt, &payloadZlib, &payloadSHA256, &item.Reason, &item.Error, &itemUpdated, &item.Activity, &item.ElapsedMS, &item.MediaSeconds, &item.FFmpegSpeedX, &startedAt, &finishedAt); err != nil {
			return out, err
		}
		item.Payload, err = decompressPlanItemPayload(payloadZlib, payloadSHA256)
		if err != nil {
			return out, fmt.Errorf("load payload for media ops item %s/%s: %w", out.Run.ID, item.ID, err)
		}
		item.UpdatedAt = mustParseTime(itemUpdated)
		item.StartedAt = mustParseTime(startedAt)
		item.FinishedAt = mustParseTime(finishedAt)
		out.Items = append(out.Items, item)
	}
	return out, rows.Err()
}

func (s *Store) populateRunCounts(run *Run) error {
	if run.ID == "" {
		return nil
	}
	return s.db.QueryRow(`SELECT COUNT(*), COALESCE(SUM(state='pending'),0), COALESCE(SUM(state='running'),0), COALESCE(SUM(state='moved'),0), COALESCE(SUM(state='deleted'),0), COALESCE(SUM(state='verified'),0), COALESCE(SUM(state='held'),0), COALESCE(SUM(state='failed'),0), COALESCE(SUM(state='superseded'),0)
FROM media_ops_items WHERE run_id=?`, run.ID).Scan(&run.Total, &run.Pending, &run.Running, &run.Moved, &run.Deleted, &run.Verified, &run.Held, &run.Failed, &run.Superseded)
}

func (s *Store) SetQueuePaused(name string, paused bool) error {
	if name != "qbt-sort" && name != "integrity-check" {
		return errors.New("only qB sorting and integrity queues support pause")
	}
	_, err := s.db.Exec(`INSERT INTO media_ops_queue_controls(queue_name, paused, revision) VALUES (?, ?, 1)
ON CONFLICT(queue_name) DO UPDATE SET paused=excluded.paused, revision=revision+1
WHERE paused<>excluded.paused`, name, paused)
	return err
}

func (s *Store) QueueControl(name string) (paused bool, revision int64, err error) {
	err = s.db.QueryRow("SELECT paused, revision FROM media_ops_queue_controls WHERE queue_name=?", name).Scan(&paused, &revision)
	if errors.Is(err, sql.ErrNoRows) {
		return false, 0, nil
	}
	return
}

func (s *Store) populateQueueStats(queue *QueueStatus) error {
	if queue == nil || strings.TrimSpace(queue.Name) == "" {
		return nil
	}
	paused, _, controlErr := s.QueueControl(queue.Name)
	if controlErr != nil {
		return controlErr
	}
	queue.Paused = paused
	cutoff := time.Now().UTC().Add(-24 * time.Hour).Format(timeLayout)
	var timingSamples int64
	var oldest, active string
	err := s.db.QueryRow(`WITH live AS (SELECT id FROM media_ops_runs WHERE status IN ('queued','running'))
SELECT COUNT(*), COUNT(*) FILTER (WHERE state='running' AND run_id IN live),
COUNT(*) FILTER (WHERE state='pending' AND run_id IN live),
COALESCE(MIN(created_at) FILTER (WHERE state='pending' AND run_id IN live),''),
COALESCE(MIN(NULLIF(active_started_at,'')) FILTER (WHERE state='running' AND run_id IN live),''),
COALESCE(SUM(finished_at<>''),0), COALESCE(SUM(finished_at>=?),0),
COUNT(CASE WHEN finished_at<>'' AND elapsed_ms>0 THEN 1 END),
COALESCE(MIN(CASE WHEN finished_at<>'' AND elapsed_ms>0 THEN elapsed_ms END),0),
COALESCE(AVG(CASE WHEN finished_at<>'' AND elapsed_ms>0 THEN elapsed_ms END),0),
COALESCE(MAX(CASE WHEN finished_at<>'' AND elapsed_ms>0 THEN elapsed_ms END),0)
FROM media_ops_items WHERE queue_name=?`, cutoff, queue.Name).Scan(
		&queue.LifetimeItems, &queue.CurrentItems, &queue.WaitingItems, &oldest, &active, &queue.FinishedItems, &queue.Past24Items,
		&timingSamples, &queue.MinElapsedMS, &queue.AverageElapsedMS, &queue.MaxElapsedMS)
	if err != nil {
		return err
	}
	age := func(stamp string) int64 {
		if t := mustParseTime(stamp); !t.IsZero() {
			return max(0, time.Since(t).Milliseconds())
		}
		return 0
	}
	queue.OldestWaitMS, queue.LongestActiveMS = age(oldest), age(active)
	queue.TimingSamples = timingSamples
	if timingSamples > 0 {
		limit := int64(1)
		offset := timingSamples / 2
		if timingSamples%2 == 0 {
			limit = 2
			offset--
		}
		rows, err := s.db.Query(`SELECT elapsed_ms FROM media_ops_items
WHERE queue_name=? AND finished_at<>'' AND elapsed_ms>0 ORDER BY elapsed_ms LIMIT ? OFFSET ?`, queue.Name, limit, offset)
		if err != nil {
			return err
		}
		values := make([]int64, 0, 2)
		for rows.Next() {
			var value int64
			if err := rows.Scan(&value); err != nil {
				_ = rows.Close()
				return err
			}
			values = append(values, value)
		}
		if err := rows.Err(); err != nil {
			_ = rows.Close()
			return err
		}
		if err := rows.Close(); err != nil {
			return err
		}
		if len(values) == 1 {
			queue.MedianElapsedMS = values[0]
		} else if len(values) == 2 {
			queue.MedianElapsedMS = (values[0] + values[1]) / 2
		}
	}
	var lastSample string
	err = s.db.QueryRow(`SELECT title, activity, media_seconds, speed_x, updated_at FROM media_ops_items
WHERE queue_name=? AND state='running' ORDER BY updated_at DESC, item_id LIMIT 1`, queue.Name).Scan(
		&queue.CurrentItem, &queue.CurrentActivity, &queue.CurrentMediaSeconds, &queue.CurrentFFmpegSpeedX, &lastSample)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	var sizeBytes, elapsedMS int64
	if strings.HasPrefix(queue.CurrentActivity, "QB MOVE PROGRESS ") && time.Since(mustParseTime(lastSample)) < 5*time.Second {
		_, scanErr := fmt.Sscanf(queue.CurrentActivity, "QB MOVE PROGRESS bytes=%d elapsed_ms=%d", &sizeBytes, &elapsedMS)
		if scanErr == nil && sizeBytes > 0 && elapsedMS > 0 {
			queue.CurrentMoveMiBPerSecond = float64(sizeBytes) * 1000 / (float64(elapsedMS) * 1024 * 1024)
		}
	}
	err = s.db.QueryRow(`SELECT size_bytes, elapsed_ms FROM media_ops_items
WHERE queue_name=? AND state='moved' AND elapsed_ms>0 ORDER BY updated_at DESC, item_id LIMIT 1`, queue.Name).Scan(&sizeBytes, &elapsedMS)
	if errors.Is(err, sql.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	if sizeBytes > 0 {
		queue.LastMoveMiBPerSecond = float64(sizeBytes) / (float64(elapsedMS) / 1000) / (1024 * 1024)
	}
	return nil
}

func (s *Store) PendingItems(runID string) ([]PlanItem, error) {
	rows, err := s.db.Query(`SELECT item_id, title, state, source_path, destination_path, destination_scope, category, size_bytes, file_modified_at, payload_zlib, payload_sha256, reason, error, updated_at
FROM media_ops_items WHERE run_id=? AND state='pending' ORDER BY source_path, item_id`, strings.TrimSpace(runID))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	items := make([]PlanItem, 0)
	for rows.Next() {
		var item PlanItem
		var updated, payloadSHA256 string
		var payloadZlib []byte
		if err := rows.Scan(&item.ID, &item.Title, &item.State, &item.SourcePath, &item.DestinationPath, &item.DestinationScope, &item.Category, &item.SizeBytes, &item.FileModifiedAt, &payloadZlib, &payloadSHA256, &item.Reason, &item.Error, &updated); err != nil {
			return nil, err
		}
		item.Payload, err = decompressPlanItemPayload(payloadZlib, payloadSHA256)
		if err != nil {
			return nil, fmt.Errorf("load payload for media ops item %s/%s: %w", runID, item.ID, err)
		}
		item.UpdatedAt = mustParseTime(updated)
		items = append(items, item)
	}
	return items, rows.Err()
}

package mediaops

import (
	"database/sql"
	"fmt"
	"net/url"
	"path/filepath"
	"time"
)

// AttachWorker connects to the service's existing store without startup migrations
// or crash recovery. Only the service knows when other workers have stopped.
func AttachWorker(path string) (*Store, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	u := url.URL{Scheme: "file", Path: abs, RawQuery: "mode=rw&_pragma=busy_timeout(5000)&_pragma=foreign_keys(ON)&_pragma=synchronous(FULL)"}
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	s := &Store{db: db}
	if _, err := s.ActiveItem(""); err != nil {
		db.Close()
		return nil, err
	}
	return s, nil
}

// PrioritizeIntegrity changes dispatch order only. Never enqueue, reset or take
// over a claim. Return exact identities for review before applying the same IDs.
func (s *Store) PrioritizeIntegrity(run string, ids []string, apply bool) ([]PlanItem, error) {
	if len(ids) == 0 || len(ids) > 256 {
		return nil, fmt.Errorf("select 1 to 256 pending integrity items")
	}
	tx, err := s.db.Begin()
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	items := make([]PlanItem, 0, len(ids))
	seen := map[string]bool{}
	for _, id := range ids {
		if id == "" || seen[id] {
			return nil, fmt.Errorf("expected unique item IDs")
		}
		seen[id] = true
		item := PlanItem{ID: id, State: "pending"}
		err = tx.QueryRow(`SELECT i.source_path,i.size_bytes,i.file_modified_at
FROM media_ops_items i JOIN media_ops_runs r ON r.id=i.run_id
WHERE i.run_id=? AND i.item_id=? AND i.state='pending' AND r.task='full-video-decode'
AND r.queue_name='integrity-check' AND r.status IN ('queued','running')`, run, id).
			Scan(&item.SourcePath, &item.SizeBytes, &item.FileModifiedAt)
		if err != nil {
			return nil, fmt.Errorf("check pending integrity item %s: %w", id, err)
		}
		items = append(items, item)
		if apply {
			if _, err := tx.Exec(`INSERT INTO media_ops_integrity_priority(run_id,item_id)
VALUES (?,?) ON CONFLICT DO NOTHING`, run, id); err != nil {
				return nil, err
			}
		}
	}
	return items, tx.Commit()
}

func (s *Store) IntegrityPriorities(run string) ([]string, error) {
	// Drive the lookup from the short list, never the full library queue.
	rows, err := s.db.Query(`SELECT p.item_id FROM media_ops_integrity_priority p
CROSS JOIN media_ops_items i ON i.run_id=p.run_id AND i.item_id=p.item_id
WHERE p.run_id=? AND i.state='pending' ORDER BY i.size_bytes,p.item_id`, run)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var ids []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		ids = append(ids, id)
	}
	return ids, rows.Err()
}

// ActiveItem uses the run/item primary key to avoid walking the library.
func (s *Store) ActiveItem(id string) (bool, error) {
	var active bool
	err := s.db.QueryRow(`SELECT EXISTS (
SELECT 1 FROM media_ops_runs r WHERE r.status IN ('queued','running','interrupted')
AND EXISTS (SELECT 1 FROM media_ops_items i WHERE i.run_id=r.id
AND i.item_id=? AND i.state IN ('pending','running')))`, id).Scan(&active)
	return active, err
}

// RecoverArrivalClaim requires the exclusive arrival worker lock. Never reset
// another queue, or completed/held items from an earlier attempt.
func (s *Store) RecoverArrivalClaim(lane, id string) error {
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	now := time.Now().UTC().Format(timeLayout)
	result, err := tx.Exec(`UPDATE media_ops_runs SET status='interrupted', phase='interrupted',
updated_at=? WHERE id=? AND task='arrival-decode' AND queue_name=? AND
(queue_name='arrival-check' OR queue_name GLOB 'arrival-check-*') AND status='running'`, now, id, lane)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err != nil || n == 0 {
		return err
	}
	if _, err := tx.Exec(`UPDATE media_ops_items SET state='pending',updated_at=?
WHERE run_id=? AND state='running'`, now, id); err != nil {
		return err
	}
	if _, err := tx.Exec(`UPDATE media_ops_run_steps SET status='interrupted',finished_at=?,updated_at=?,
elapsed_ms=MAX(0, CAST((julianday(?) - julianday(started_at)) * 86400000 AS INTEGER))
WHERE run_id=? AND finished_at=''`, now, now, now, id); err != nil {
		return err
	}
	return tx.Commit()
}

// ClaimWorkerRun never recovers a running job or selects a different run.
func (s *Store) ClaimWorkerRun(queue, task, id string) error {
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	now := time.Now().UTC().Format(timeLayout)
	run, err := scanRun(tx.QueryRow(`UPDATE media_ops_runs SET status='running',phase='planning',
claimed_at=?,updated_at=?,last_error='',activity='Preparing reviewed files'
WHERE id=? AND queue_name=? AND task=? AND status IN ('queued','interrupted')
AND NOT EXISTS (SELECT 1 FROM media_ops_runs WHERE queue_name=? AND status='running')
RETURNING `+runSelectColumns, now, now, id, queue, task, queue))
	if err != nil {
		return fmt.Errorf("claim worker run %s: %w", id, err)
	}
	if err := recordRunStepTx(tx, run, now); err != nil {
		return err
	}
	return tx.Commit()
}

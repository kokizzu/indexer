package mediaops

import (
	"database/sql"
	"fmt"
	"net/url"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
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
	// An attached worker may be newer than the service. Bootstrap only this
	// queue in the same transaction as the selection, never run startup recovery.
	if apply {
		if _, err := tx.Exec(integrityPrioritySchema); err != nil {
			return nil, fmt.Errorf("initialize integrity priorities: %w", err)
		}
	}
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

// Retain the original queue key, including any priority, across folder renames.
type IntegrityRename struct {
	Before, After PlanItem
}

// IntegrityFolderChange limits path updates to sibling renames and promotions
// of an unchanged title between sibling library roots. The caller must have
// completed the filesystem rename; this is not a mount or ownership check.
func IntegrityFolderChange(src, dst string) bool {
	if src == dst || !filepath.IsAbs(src) || !filepath.IsAbs(dst) ||
		filepath.Clean(src) != src || filepath.Clean(dst) != dst {
		return false
	}
	from, to := filepath.Dir(src), filepath.Dir(dst)
	return from == to || (filepath.Base(src) == filepath.Base(dst) &&
		filepath.Dir(from) == filepath.Dir(to) && filepath.Dir(from) != "/")
}

var growingMarker = regexp.MustCompile("^(.+) \\[([0-9,-]+)(of_|of([1-9][0-9]{0,4})E|E)w0\\]((?:=check)?(?:=raw)?)$")
var episodeSpan = regexp.MustCompile("^([1-9][0-9]{0,4})?(-?)([1-9][0-9]{0,4})?$")

// A lone count starts at one. In a list, "-7,13" and "7-7,13" differ.
func markerEpisodes(raw string, limit int) map[int]bool {
	parts := strings.Split(raw, ",")
	episodes := make(map[int]bool)
	last := 0
	for i, part := range parts {
		span := episodeSpan.FindStringSubmatch(part)
		if span == nil {
			return nil
		}
		start, _ := strconv.Atoi(span[1])
		end, _ := strconv.Atoi(span[3])
		if span[2] == "" {
			if end != 0 || (i == 0 && len(parts) > 1 && start != 1) {
				return nil
			}
			end = start
			if i == 0 {
				start = 1
			}
		} else if start == 0 && i == 0 {
			start = 1
		}
		if start <= last || end < start || (limit > 0 && end > limit) {
			return nil
		}
		for n := start; n <= end; n++ {
			episodes[n] = true
		}
		last = end
	}
	return episodes
}

func growingCoverage(src, dst string) bool {
	a, b := growingMarker.FindStringSubmatch(src), growingMarker.FindStringSubmatch(dst)
	if a == nil || b == nil || a[1] != b[1] || a[5] != b[5] {
		return false
	}
	if a[3] != b[3] && !(a[3] == "of_" && b[4] != "") {
		return false
	}
	limit, _ := strconv.Atoi(b[4])
	before, after := markerEpisodes(a[2], limit), markerEpisodes(b[2], limit)
	if len(before) == 0 || len(after) <= len(before) {
		return false
	}
	for n := range before {
		if !after[n] {
			return false
		}
	}
	return true
}

// A recorded promotion may complete the marker and retire =check, but must
// retain the series, season, edition, known total and every previous episode.
func integrityPromotion(src, dst string) bool {
	if !filepath.IsAbs(src) || !filepath.IsAbs(dst) || filepath.Clean(src) != src || filepath.Clean(dst) != dst {
		return false
	}
	from, to := filepath.Dir(src), filepath.Dir(dst)
	if filepath.Dir(from) != filepath.Dir(to) || filepath.Dir(from) == "/" {
		return false
	}
	switch filepath.Base(from) + ":" + filepath.Base(to) {
	case "_as-new:_as", "_ws2sort:_ws", "_es2sort:_es":
	default:
		return false
	}
	a := growingMarker.FindStringSubmatch(filepath.Base(src))
	b := growingMarker.FindStringSubmatch(filepath.Base(dst))
	if a == nil || b == nil || a[1] != b[1] || a[3] == "E" || b[3] != "E" ||
		(a[5] != b[5] && !(a[5] == "=check" && b[5] == "")) {
		return false
	}
	total, err := strconv.Atoi(b[2])
	if err != nil || total < 1 || total > 99999 || strconv.Itoa(total) != b[2] ||
		(a[4] != "" && a[4] != b[2]) {
		return false
	}
	return len(markerEpisodes(a[2], total)) > 0
}

// IndexedIntegrityMarker resolves indexed count increases and season promotions.
// The repair caller must still verify each pending file against the live index.
func (s *Store) IndexedIntegrityMarker(run, src string) (string, time.Time, error) {
	var dst, recorded string
	var scope, task, status string
	var indexed int
	err := s.db.QueryRow("SELECT m.destination_path,m.created_at,m.destination_scope,m.indexed,r.task,r.status FROM media_ops_moves m "+
		"JOIN media_ops_runs r ON r.id=m.run_id WHERE m.run_id=? AND m.item_id='reconcile' "+
		"AND m.source_path=? AND r.id LIKE 'external-path-%'",
		run, src).Scan(&dst, &recorded, &scope, &indexed, &task, &status)
	if err != nil {
		return "", time.Time{}, err
	}
	// Earlier sibling renames refreshed the shared parent instead of the title.
	if (scope != dst && scope != filepath.Dir(dst)) || indexed != 1 || task != "external-path-change" || status != "completed" {
		return "", time.Time{}, fmt.Errorf("unexpected receipt: scope=%q indexed=%d task=%q status=%q", scope, indexed, task, status)
	}
	if !(IntegrityFolderChange(src, dst) && growingCoverage(src, dst)) && !integrityPromotion(src, dst) {
		return "", time.Time{}, fmt.Errorf("not a growing sibling marker rename or season promotion")
	}
	when, err := time.Parse(time.RFC3339Nano, recorded)
	return dst, when, err
}

func (s *Store) FollowIntegrityRenames(changes []IntegrityRename) error {
	return s.followIntegrityRenames("", changes)
}

// RepairIntegrityRenames requires every reviewed identity to still be pending
// in the selected run. Intermediate hops are invisible until commit.
func (s *Store) RepairIntegrityRenames(run string, changes []IntegrityRename) error {
	if run == "" || len(changes) == 0 {
		return fmt.Errorf("missing integrity selection")
	}
	return s.followIntegrityRenames(run, changes)
}

func (s *Store) followIntegrityRenames(requiredRun string, changes []IntegrityRename) error {
	if len(changes) == 0 {
		return nil
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if requiredRun != "" {
		if _, err := tx.Exec(integrityAliasSchema); err != nil {
			return fmt.Errorf("initialize integrity aliases: %w", err)
		}
	}
	for _, change := range changes {
		old, next := change.Before, change.After
		src, dst := filepath.Dir(old.SourcePath), filepath.Dir(next.SourcePath)
		if old.ID == "" || next.ID == "" || old.SizeBytes <= 0 || old.FileModifiedAt <= 0 ||
			old.SizeBytes != next.SizeBytes || old.FileModifiedAt != next.FileModifiedAt ||
			filepath.Base(old.SourcePath) != filepath.Base(next.SourcePath) ||
			!(IntegrityFolderChange(src, dst) || (requiredRun != "" && integrityPromotion(src, dst))) {
			return fmt.Errorf("invalid integrity rename")
		}
		var run, id string
		err := tx.QueryRow(`SELECT i.run_id,i.item_id FROM media_ops_runs r
CROSS JOIN media_ops_items i ON i.run_id=r.id
WHERE r.task='full-video-decode' AND r.queue_name='integrity-check'
AND r.status IN ('queued','running','interrupted') AND i.state='pending'
AND i.item_id=COALESCE((SELECT item_id FROM media_ops_integrity_alias WHERE identity=? AND run_id=r.id),?)
AND i.source_path=? AND i.size_bytes=? AND i.file_modified_at=?`, old.ID, old.ID, old.SourcePath, old.SizeBytes, old.FileModifiedAt).Scan(&run, &id)
		if err == sql.ErrNoRows && requiredRun == "" {
			continue
		}
		if err != nil {
			return err
		}
		if requiredRun != "" && run != requiredRun {
			return fmt.Errorf("integrity run changed for %s", old.SourcePath)
		}
		var conflict bool
		if err := tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM media_ops_runs r
CROSS JOIN media_ops_items i ON i.run_id=r.id AND i.item_id=COALESCE(
  (SELECT item_id FROM media_ops_integrity_alias WHERE identity=? AND run_id=r.id),?)
WHERE (i.run_id<>? OR i.item_id<>?) AND (r.id=? OR
(r.status IN ('queued','running','interrupted') AND i.state IN ('pending','running'))))`, next.ID, next.ID, run, id, run).Scan(&conflict); err != nil {
			return err
		}
		if conflict {
			return fmt.Errorf("destination integrity identity already claimed: %s", next.SourcePath)
		}
		if _, err := tx.Exec(`UPDATE media_ops_items SET source_path=? WHERE run_id=? AND item_id=? AND state='pending'`, next.SourcePath, run, id); err != nil {
			return err
		}
		if _, err := tx.Exec(`INSERT INTO media_ops_integrity_alias(run_id,item_id,identity) VALUES(?,?,?)
ON CONFLICT(run_id,item_id) DO UPDATE SET identity=excluded.identity`, run, id, next.ID); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// A volume worker may have loaded its list hours before a sibling rename.
func (s *Store) ClaimIntegrityItem(run string, item PlanItem) (PlanItem, error) {
	tx, err := s.db.Begin()
	if err != nil {
		return item, err
	}
	defer tx.Rollback()
	now := time.Now().UTC().Format(timeLayout)
	err = tx.QueryRow(`UPDATE media_ops_items SET state='running',error='',updated_at=?,
active_started_at=CASE WHEN active_started_at='' THEN ? ELSE active_started_at END
WHERE run_id=? AND item_id=? AND state='pending' AND size_bytes=? AND file_modified_at=?
AND EXISTS(SELECT 1 FROM media_ops_runs WHERE id=? AND (
    (task='full-video-decode' AND queue_name='integrity-check' AND status IN ('queued','running'))
    OR (task='arrival-decode' AND status='running'
        AND (queue_name='arrival-check' OR queue_name GLOB 'arrival-check-*'))))
RETURNING source_path`, now, now, run, item.ID, item.SizeBytes, item.FileModifiedAt, run).Scan(&item.SourcePath)
	if err != nil {
		return item, err
	}
	if _, err := tx.Exec("UPDATE media_ops_runs SET updated_at=? WHERE id=?", now, run); err != nil {
		return item, err
	}
	return item, tx.Commit()
}

// ActiveItem uses the run/item primary key to avoid walking the library.
func (s *Store) ActiveItem(id string) (bool, error) {
	var active bool
	err := s.db.QueryRow(`SELECT EXISTS (
SELECT 1 FROM media_ops_runs r WHERE r.status IN ('queued','running','interrupted')
AND EXISTS (SELECT 1 FROM media_ops_items i WHERE i.run_id=r.id
AND i.item_id=? AND i.state IN ('pending','running')))`, id).Scan(&active)
	if err != nil || active {
		return active, err
	}
	// AttachWorker may be reading an older service database before deployment.
	var aliases bool
	if err := s.db.QueryRow("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_ops_integrity_alias')").Scan(&aliases); err != nil || !aliases {
		return false, err
	}
	err = s.db.QueryRow(`SELECT EXISTS(SELECT 1 FROM media_ops_integrity_alias a
CROSS JOIN media_ops_items i ON i.run_id=a.run_id AND i.item_id=a.item_id
JOIN media_ops_runs r ON r.id=a.run_id WHERE a.identity=? AND i.state IN ('pending','running')
AND r.status IN ('queued','running','interrupted'))`, id).Scan(&active)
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
	// Explicit resume can recover a failed claim, but never replay a terminal
	// file or compete with a replacement run submitted after the failure.
	run, err := scanRun(tx.QueryRow(`UPDATE media_ops_runs SET status='running',phase='planning',finished_at='',
claimed_at=?,updated_at=?,last_error='',activity='Preparing reviewed files'
WHERE id=? AND queue_name=? AND task=? AND (status IN ('queued','interrupted') OR (
    task='arrival-decode' AND status='partial' AND phase='completed'
    AND last_error LIKE '%: could not persist running state: sql: no rows in result set'
    AND EXISTS(SELECT 1 FROM media_ops_items WHERE run_id=media_ops_runs.id)
    AND NOT EXISTS(SELECT 1 FROM media_ops_items i WHERE i.run_id=media_ops_runs.id
        AND (i.state<>'pending' OR EXISTS(
            SELECT 1 FROM media_ops_runs r CROSS JOIN media_ops_items j
            ON j.run_id=r.id AND j.item_id=i.item_id
            WHERE r.id<>i.run_id AND (j.state='verified' OR
                (r.status IN ('queued','running','interrupted') AND j.state IN ('pending','running'))))))))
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

package mediaops

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"time"
)

type FollowUp struct {
	Scope      string
	Lane       string
	Generation int
}

// CheckFollowUpRelocation checks the same subtree and lane keys used by the move.
func (s *Store) CheckFollowUpRelocation(src, dst string) error {
	for _, path := range []string{src, dst} {
		if !filepath.IsAbs(path) || filepath.Clean(path) != path || path == "/" {
			return errors.New("expected absolute non-root follow-up paths")
		}
	}
	if src == dst {
		return nil
	}
	var scope, lane string
	err := s.db.QueryRow(`SELECT d.scope,d.lane FROM media_ops_followups AS s
JOIN media_ops_followups AS d ON d.scope=?2 || substr(s.scope,length(?1)+1) AND d.lane=s.lane
WHERE s.scope=?1 OR substr(s.scope,1,length(?1)+1)=?1 || '/' LIMIT 1`, src, dst).Scan(&scope, &lane)
	if errors.Is(err, sql.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	return fmt.Errorf("destination follow-up already exists: %s at %s", lane, scope)
}

// RelocateFollowUps keeps the atomic UPDATE as the final guard against races.
func (s *Store) RelocateFollowUps(src, dst string) error {
	if err := s.CheckFollowUpRelocation(src, dst); err != nil || src == dst {
		return err
	}
	_, err := s.db.Exec(`UPDATE media_ops_followups
SET scope=?2 || substr(scope,length(?1)+1), generation=generation+1
WHERE scope=?1 OR substr(scope,1,length(?1)+1)=?1 || '/'`, src, dst)
	return err
}

// A single reader per lane leaves the job pending until its result is committed.
// A crash can repeat a metadata read, but never a move, download or decode.
func (s *Store) NextFollowUp(lane string) (FollowUp, error) {
	var job FollowUp
	err := s.db.QueryRow(`SELECT scope,lane,generation FROM media_ops_followups
 WHERE lane=? AND state='pending' ORDER BY updated_at,scope LIMIT 1`, lane).Scan(&job.Scope, &job.Lane, &job.Generation)
	if errors.Is(err, sql.ErrNoRows) {
		return FollowUp{}, nil
	}
	return job, err
}

func (s *Store) FinishFollowUp(job FollowUp, state, reason string) error {
	if (state != "completed" && state != "review" && state != "deferred") || reason == "" {
		return errors.New("invalid follow-up result")
	}
	_, err := s.db.Exec(`UPDATE media_ops_followups SET state=?,reason=?,updated_at=?
 WHERE scope=? AND lane=? AND generation=? AND state='pending'`, state, reason, time.Now().UTC().Format(timeLayout), job.Scope, job.Lane, job.Generation)
	return err
}

func (w Workflow) ReviewScope(ctx context.Context, job FollowUp) (string, string, error) {
	body, err := json.Marshal(job)
	if err != nil {
		return "", "", err
	}
	out, err := w.runTargetWithIO(ctx, "media-ops-followup", map[string]string{"MEDIA_REVIEW_STDIN": "1"}, bytes.NewReader(body), nil)
	if err != nil {
		return "", "", err
	}
	var result struct{ State, Reason string }
	if err = json.Unmarshal(out, &result); err != nil {
		return "", "", err
	}
	return result.State, result.Reason, nil
}

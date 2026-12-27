package mediaops

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"
)

type FollowUp struct {
	Scope      string
	Lane       string
	Generation int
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

package mediaops

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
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

// SupersedeSubtitleReview retires only an inventory-backed old reminder after
// the caller verifies the move chain and the final flat inventory. Empty token
// previews; a matching token updates the old row, retaining its original reason.
func (s *Store) SupersedeSubtitleReview(src, dst string, started, finished time.Time, files map[string]string, token string) (string, error) {
	return s.supersedeReview(src, dst, started, finished, files, token, nil, "english-subtitles")
}

func (s *Store) SupersedeMergedSubtitleReview(src, dst string, finished time.Time, files map[string]string, merge SubtitleMerge, token string) (string, error) {
	return s.supersedeReview(src, dst, merge.Started, finished, files, token, &merge, "english-subtitles")
}

func (s *Store) SupersedeMergedCoverageReview(src, dst string, finished time.Time, files map[string]string, merge SubtitleMerge, token string) (string, error) {
	return s.supersedeReview(src, dst, merge.Started, finished, files, token, &merge, "episode-coverage")
}

// Only retire a single-episode gap report when the successor independently
// confirms the total and each episode has one unambiguous file.
func mergedGapReason(src, dst, member string, files map[string]string) (string, error) {
	bad := errors.New("expected exact single-episode source and complete numbered successor")
	base := strings.TrimSuffix(filepath.Base(dst), fmt.Sprintf(" [%dEw0]", len(files)))
	if len(files) < 2 || base == filepath.Base(dst) || !regexp.MustCompile(` S[0-9]{2}$`).MatchString(base) {
		return "", bad
	}
	pattern := strings.ReplaceAll(regexp.QuoteMeta(base), " ", "[. ]")
	re := regexp.MustCompile(`(?i)^` + pattern + `E([0-9]{2,3})[. ](480|720|1080|2160)p[. ].+\.(mkv|mp4)$`)
	seen := map[int]bool{}
	var single int
	for name := range files {
		match := re.FindStringSubmatch(name)
		if match == nil {
			return "", bad
		}
		n, _ := strconv.Atoi(match[1])
		if n < 1 || n > len(files) || seen[n] {
			return "", bad
		}
		seen[n] = true
		if name == member {
			single = n
		}
	}
	if single == 0 || filepath.Base(src) != fmt.Sprintf("%s [%d-%dof_w0]", base, single, single) {
		return "", bad
	}
	var missing []string
	for n := 1; n <= len(files); n++ {
		if n != single {
			missing = append(missing, strconv.Itoa(n))
		}
	}
	return "Unqueued: " + strings.Join(missing, ",") + "; qB: none; stalled 7d: none; verify library aliases and total", nil
}

// Older subtitle reviews sampled just one name. Require one complete, verified
// pre-move inventory, not a union of unrelated checks or a filename-only match.
func verifiedArrival(tx *sql.Tx, src string, started time.Time, files map[string]string) (string, error) {
	rows, err := tx.Query(`SELECT r.id,r.finished_at,i.source_path,i.size_bytes,i.file_modified_at,i.state
FROM media_ops_runs r CROSS JOIN media_ops_items i ON i.run_id=r.id
WHERE r.task='arrival-decode' AND r.status='completed' AND substr(i.source_path,1,length(?1))=?1
ORDER BY r.id`, src+"/")
	if err != nil {
		return "", err
	}
	defer rows.Close()
	var run string
	var seen map[string]bool
	for rows.Next() {
		var id, finished, path, state string
		var size, modified int64
		if err := rows.Scan(&id, &finished, &path, &size, &modified, &state); err != nil {
			return "", err
		}
		if id != run {
			if len(seen) == len(files) {
				return run, nil
			}
			run, seen = id, make(map[string]bool)
		}
		name := filepath.Base(path)
		end, err := time.Parse(timeLayout, finished)
		if seen == nil || err != nil || !end.Before(started) || state != "verified" ||
			size <= 0 || modified <= 0 || path != filepath.Join(src, name) || seen[name] ||
			!strings.HasPrefix(files[name], fmt.Sprintf("%d:%d:", size, modified)) {
			seen = nil
			continue
		}
		seen[name] = true
	}
	if err := rows.Err(); err != nil {
		return "", err
	}
	if len(seen) != len(files) {
		return "", errors.New("no matching complete pre-move arrival verification")
	}
	return run, nil
}

func (s *Store) supersedeReview(src, dst string, started, finished time.Time, files map[string]string, token string, merge *SubtitleMerge, lane string) (string, error) {
	if merge != nil && (merge.Bytes <= 0 || !strings.HasPrefix(files[merge.Member], fmt.Sprintf("%d:", merge.Bytes)) ||
		merge.Finished.Before(merge.Started) || finished.Before(merge.Finished)) {
		return "", errors.New("merged member or interval mismatch")
	}
	if src == dst || started.IsZero() || finished.Before(started) {
		return "", errors.New("invalid review move interval")
	}
	tx, err := s.db.Begin()
	if err != nil {
		return "", err
	}
	defer tx.Rollback()
	type snapshot struct {
		Scope, Reason, Updated string
		Generation             int
	}
	rows := []snapshot{{Scope: src}, {Scope: dst}}
	var gap, arrival string
	if lane == "episode-coverage" {
		if merge == nil {
			return "", errors.New("missing merge")
		}
		gap, err = mergedGapReason(src, dst, merge.Member, files)
		if err != nil {
			return "", err
		}
	}
	for i := range rows {
		r := &rows[i]
		state := "review"
		if i == 1 && gap != "" {
			state = "completed"
		}
		err := tx.QueryRow(`SELECT reason,updated_at,generation FROM media_ops_followups
WHERE scope=? AND lane=? AND state=?`, r.Scope, lane, state).Scan(&r.Reason, &r.Updated, &r.Generation)
		if err != nil {
			return "", err
		}
		stamp, err := time.Parse(timeLayout, r.Updated)
		if err != nil || (i == 0 && !stamp.Before(started)) || (i == 1 && !stamp.After(finished)) {
			return "", errors.New("review timestamps do not bracket the move")
		}
		if gap != "" {
			want := gap
			if i == 1 {
				want = fmt.Sprintf("Local numbering covers known season total %d", len(files))
			}
			if r.Reason != want {
				return "", fmt.Errorf("coverage evidence mismatch at %s: %q", r.Scope, r.Reason)
			}
			continue
		}
		header, sample, ok := strings.Cut(r.Reason, "): ")
		var missing, total int
		_, err = fmt.Sscanf(header, "Check hardsubs, sidecars or dialogue (%d/%d", &missing, &total)
		if !ok || err != nil || missing < 1 || missing > total || (i == 1 && total != len(files)) {
			return "", errors.New("expected full destination subtitle review")
		}
		names := strings.Split(sample, ", ")
		if merge != nil && i == 0 && (total != 1 || sample != merge.Member) {
			return "", errors.New("old subtitle reminder does not name the merged member")
		}
		if i == 0 && merge == nil && total == len(files) && missing > 3 && (len(names) == 1 || len(names) == 3) {
			arrival, err = verifiedArrival(tx, src, started, files)
			if err != nil {
				return "", err
			}
		} else if (i == 0 && (missing != total || total > 3)) || len(names) != min(3, missing) {
			return "", errors.New("incomplete subtitle review member list")
		}
		if i == 1 && arrival != "" && r.Reason != rows[0].Reason && !strings.HasPrefix(r.Reason, rows[0].Reason+", ") {
			return "", errors.New("successor subtitle sample or count differs")
		}
		seen := map[string]bool{}
		for _, name := range names {
			if seen[name] || files[name] == "" {
				return "", errors.New("missing or ambiguous subtitle review member")
			}
			seen[name] = true
		}
	}
	evidence := []any{rows, files, started, finished}
	if arrival != "" {
		evidence = append(evidence, arrival)
	}
	if merge != nil {
		evidence = append(evidence, merge)
	}
	data, err := json.Marshal(evidence)
	if err != nil {
		return "", err
	}
	digest := fmt.Sprintf("%x", sha256.Sum256(data))
	if token == "" {
		return digest, nil
	}
	if token != digest {
		return "", errors.New("review changed since preview")
	}
	_, err = tx.Exec(`UPDATE media_ops_followups SET state='superseded',generation=generation+1,updated_at=?
WHERE scope=? AND lane=? AND state='review'`, time.Now().UTC().Format(timeLayout), src, lane)
	if err != nil {
		return "", err
	}
	return digest, tx.Commit()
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

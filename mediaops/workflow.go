package mediaops

import (
	"bufio"
	"bytes"
	"compress/zlib"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
)

const (
	planRelative    = "state/media-sort/sorter/sort_finished_qbt_current_plan.tsv"
	resultsRelative = "state/media-sort/sorter/sort_finished_qbt_current_results.tsv"
	planGroupPrefix = "MEDIAOPS_PLAN_GROUP\t"
)

type Workflow struct {
	Dir string
}

type ApplyResult struct {
	ID     string
	Result string
	Detail string
}

func (w Workflow) Validate() error {
	if w.Dir == "" {
		return errors.New("media sorter workflow directory is not configured")
	}
	for _, path := range []string{"Makefile", filepath.Join("scripts", "media-sort", "sort_finished_qbt_current.py")} {
		if _, err := os.Stat(filepath.Join(w.Dir, path)); err != nil {
			return fmt.Errorf("media sorter workflow is unavailable (%s): %w", path, err)
		}
	}
	return nil
}

func (w Workflow) Plan(ctx context.Context, onLine func(string)) ([]PlanItem, error) {
	if err := w.runTarget(ctx, "plan-sort-finished-qbt-current", onLine); err != nil {
		return nil, err
	}
	return ReadPlan(filepath.Join(w.Dir, planRelative))
}

func (w Workflow) PlanGroups(ctx context.Context, onLine func(string), onGroup func([]PlanItem) error) error {
	groupNumber := 0
	var groupErr error
	runErr := w.runTargetWithEnvLines(ctx, "plan-sort-finished-qbt-current-stream", nil, func(line string, stderr bool) error {
		if !stderr && strings.HasPrefix(line, planGroupPrefix) {
			if groupErr != nil {
				return nil
			}
			groupNumber++
			rows, err := decodePlanGroup(strings.TrimPrefix(line, planGroupPrefix))
			if err != nil {
				groupErr = fmt.Errorf("decode plan group %d: %w", groupNumber, err)
				return groupErr
			}
			items, err := planItemsFromRows(rows)
			if err != nil {
				groupErr = fmt.Errorf("map plan group %d: %w", groupNumber, err)
				return groupErr
			}
			if onGroup != nil {
				if err := onGroup(items); err != nil {
					groupErr = fmt.Errorf("process plan group %d: %w", groupNumber, err)
					return groupErr
				}
			}
			return nil
		}
		if onLine != nil {
			onLine(line)
		}
		return nil
	})
	return runErr
}

// PlanGroupsBuffered lets the planner produce the next title while the caller
// persists or processes the current one. The one-group buffer bounds memory
// and applies backpressure when downstream work falls behind.
func (w Workflow) PlanGroupsBuffered(ctx context.Context, onLine func(string), onGroup func([]PlanItem) error) error {
	planCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	groups := make(chan []PlanItem, 1)
	planDone := make(chan error, 1)
	go func() {
		err := w.PlanGroups(planCtx, onLine, func(items []PlanItem) error {
			select {
			case groups <- items:
				return nil
			case <-planCtx.Done():
				return planCtx.Err()
			}
		})
		close(groups)
		planDone <- err
	}()

	var consumeErr error
	for group := range groups {
		if consumeErr != nil || onGroup == nil {
			continue
		}
		if err := onGroup(group); err != nil {
			consumeErr = err
			cancel()
		}
	}
	return errors.Join(consumeErr, <-planDone)
}

func (w Workflow) ApplySelected(ctx context.Context, hashes []string, onLine func(string)) ([]ApplyResult, error) {
	selection, err := selectedHashes(hashes)
	if err != nil {
		return nil, fmt.Errorf("invalid qBittorrent hash selection for apply: %w", err)
	}
	resultsPath := filepath.Join(w.Dir, resultsRelative)
	before, err := sorterStateStamp(resultsPath)
	if err != nil {
		return nil, fmt.Errorf("read prior apply receipt state: %w", err)
	}
	runErr := w.runTargetWithEnv(ctx, "apply-sort-finished-qbt-current-selected", map[string]string{"QBT_SORT_HASHES": selection}, onLine)
	after, afterErr := sorterStateStamp(resultsPath)
	if afterErr != nil {
		if runErr != nil {
			return nil, errors.Join(runErr, fmt.Errorf("read apply receipt state: %w", afterErr))
		}
		return nil, fmt.Errorf("read apply receipt state: %w", afterErr)
	}
	if after == "" || after == before {
		return nil, errors.Join(runErr, errors.New("sorter did not write a fresh apply receipt"))
	}
	results, readErr := ReadApplyResults(resultsPath)
	if runErr != nil || readErr != nil {
		return results, errors.Join(runErr, readErr)
	}
	return results, nil
}

func (w Workflow) VerifySelected(ctx context.Context, hashes []string, onLine func(string)) error {
	selection, err := selectedHashes(hashes)
	if err != nil {
		return fmt.Errorf("invalid qBittorrent hash selection for verification: %w", err)
	}
	return w.runTargetWithEnv(ctx, "verify-sort-finished-qbt-current-selected", map[string]string{"QBT_SORT_HASHES": selection}, onLine)
}

func (w Workflow) VerifyIntegrity(ctx context.Context, path string, onLine func(string)) error {
	path = filepath.Clean(strings.TrimSpace(path))
	if !filepath.IsAbs(path) || path == string(filepath.Separator) {
		return errors.New("integrity-check path must be a non-root absolute path")
	}
	return w.runTargetWithEnv(ctx, "media-ops-integrity-check", map[string]string{"MEDIA_AUDIT_FILE": path}, onLine)
}

func (w Workflow) runTarget(ctx context.Context, target string, onLine func(string)) error {
	return w.runTargetWithEnv(ctx, target, nil, onLine)
}

func (w Workflow) runTargetWithEnv(ctx context.Context, target string, values map[string]string, onLine func(string)) error {
	return w.runTargetWithEnvLines(ctx, target, values, func(line string, _ bool) error {
		if onLine != nil {
			onLine(line)
		}
		return nil
	})
}

func (w Workflow) runTargetWithEnvLines(ctx context.Context, target string, values map[string]string, onLine func(string, bool) error) error {
	if err := w.Validate(); err != nil {
		return err
	}
	cmd := exec.CommandContext(ctx, "make", "-s", target)
	cmd.Dir = w.Dir
	if len(values) > 0 {
		env := make([]string, 0, len(os.Environ())+len(values))
		for _, entry := range os.Environ() {
			key, _, _ := strings.Cut(entry, "=")
			if _, replaced := values[key]; !replaced {
				env = append(env, entry)
			}
		}
		for key, value := range values {
			env = append(env, key+"="+value)
		}
		cmd.Env = env
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("start sorter target %s: %w", target, err)
	}
	var callbacks sync.Mutex
	var callbackErr error
	var readers sync.WaitGroup
	read := func(pipe io.Reader, stderr bool) {
		defer readers.Done()
		reader := bufio.NewReader(pipe)
		for {
			line, readErr := reader.ReadString('\n')
			if len(line) > 0 {
				line = strings.TrimSuffix(line, "\n")
				line = strings.TrimSuffix(line, "\r")
				callbacks.Lock()
				if onLine != nil {
					if err := onLine(line, stderr); err != nil && callbackErr == nil {
						callbackErr = err
					}
				}
				callbacks.Unlock()
			}
			if readErr != nil {
				if !errors.Is(readErr, io.EOF) {
					callbacks.Lock()
					if callbackErr == nil {
						callbackErr = fmt.Errorf("read sorter target %s output: %w", target, readErr)
					}
					callbacks.Unlock()
				}
				return
			}
		}
	}
	readers.Add(2)
	go read(stdout, false)
	go read(stderr, true)
	readers.Wait()
	waitErr := cmd.Wait()
	callbacks.Lock()
	defer callbacks.Unlock()
	if waitErr != nil {
		waitErr = fmt.Errorf("sorter target %s: %w", target, waitErr)
	}
	return errors.Join(callbackErr, waitErr)
}

func ReadPlan(path string) ([]PlanItem, error) {
	rows, err := readTSV(path)
	if err != nil {
		return nil, err
	}
	return planItemsFromRows(rows)
}

func decodePlanGroup(payload string) ([]map[string]string, error) {
	trimmed := strings.TrimSpace(payload)
	if len(trimmed) < 2 || trimmed[0] != '[' || trimmed[len(trimmed)-1] != ']' {
		return nil, errors.New("plan group must be a JSON array")
	}
	var encodedRows []json.RawMessage
	if err := json.Unmarshal([]byte(trimmed), &encodedRows); err != nil {
		return nil, err
	}
	rows := make([]map[string]string, len(encodedRows))
	for index, encoded := range encodedRows {
		encoded = bytes.TrimSpace(encoded)
		if len(encoded) < 2 || encoded[0] != '{' || encoded[len(encoded)-1] != '}' {
			return nil, fmt.Errorf("row %d must be a JSON object", index+1)
		}
		if err := json.Unmarshal(encoded, &rows[index]); err != nil {
			return nil, fmt.Errorf("row %d: %w", index+1, err)
		}
	}
	return rows, nil
}

func planItemsFromRows(rows []map[string]string) ([]PlanItem, error) {
	items := make([]PlanItem, 0, len(rows))
	for _, row := range rows {
		id := strings.TrimSpace(row["hash"])
		if id == "" {
			continue
		}
		destination := strings.TrimSpace(row["destination"])
		if destination == "" {
			destination = strings.TrimSpace(row["destination_dir"])
		}
		destinationScope := cleanDestinationScope(row["destination_dir"])
		if destinationScope == "" && strings.TrimSpace(row["destination"]) != "" {
			destinationScope = filepath.Dir(filepath.Clean(destination))
		}
		state := "held"
		if strings.EqualFold(strings.TrimSpace(row["status"]), "apply") {
			state = "pending"
		}
		size, _ := strconv.ParseInt(strings.TrimSpace(row["source_size"]), 10, 64)
		mergeCount, _ := strconv.Atoi(strings.TrimSpace(row["merge_count"]))
		reason := strings.TrimSpace(row["reason"])
		if action := strings.TrimSpace(row["action"]); action != "" {
			reason = strings.TrimSpace(action + ": " + reason)
		}
		item := PlanItem{
			ID: id, Title: firstNonEmpty(row["qbt_name"], id), State: state,
			SourcePath: strings.TrimSpace(row["source"]), DestinationPath: destination, DestinationScope: destinationScope,
			Category: categoryFrom(destination), SizeBytes: size, Reason: reason, MergeCount: mergeCount,
		}
		if strings.TrimSpace(row["merge_plan"]) != "" || strings.TrimSpace(row["merge_sources"]) != "" {
			changes, changeErr := readPlanPathChanges(row["merge_plan"], row["merge_sources"], destinationScope)
			if changeErr != nil {
				item.State = "held"
				item.Reason = strings.TrimSpace(item.Reason + "; safety hold: " + changeErr.Error())
			} else {
				item.PathChanges = changes
			}
		}
		if raw := strings.TrimSpace(row["cleanup_extras"]); raw != "" {
			var entries []struct {
				Path string `json:"path"`
			}
			if err := json.Unmarshal([]byte(raw), &entries); err != nil {
				item.State = "held"
				item.Reason = strings.TrimSpace(item.Reason + "; safety hold: invalid cleanup snapshot")
			} else {
				for _, entry := range entries {
					if entry.Path != "" {
						item.CleanupPaths = append(item.CleanupPaths, entry.Path)
					}
				}
			}
		}
		items = append(items, item)
	}
	return items, nil
}

func readPlanPathChanges(mergePlan, mergeSources, destinationScope string) ([]PathChange, error) {
	changes := make([]PathChange, 0)
	for _, serialized := range strings.Split(strings.TrimSpace(mergePlan), "|") {
		if serialized == "" {
			continue
		}
		parts := strings.SplitN(serialized, "=>", 3)
		if len(parts) != 3 {
			return nil, errors.New("invalid merge path change")
		}
		mode := strings.TrimSpace(parts[0])
		source := filepath.Clean(strings.TrimSpace(parts[1]))
		destination := filepath.Clean(strings.TrimSpace(parts[2]))
		if !filepath.IsAbs(source) || source == string(filepath.Separator) || !filepath.IsAbs(destination) || destination == string(filepath.Separator) {
			return nil, errors.New("merge paths must be non-root absolute paths")
		}
		switch mode {
		case "move":
			changes = append(changes, PathChange{SourcePath: source, DestinationPath: destination, DestinationScope: filepath.Dir(destination)})
		case "delete":
			if !filepath.IsAbs(destinationScope) || filepath.Clean(destinationScope) == string(filepath.Separator) {
				return nil, errors.New("merge destination scope must be a non-root absolute path")
			}
			changes = append(changes, PathChange{SourcePath: source, DestinationScope: filepath.Clean(destinationScope)})
		default:
			return nil, errors.New("unknown merge path operation")
		}
	}
	for _, rawSource := range strings.Split(mergeSources, ";") {
		source := strings.TrimSpace(rawSource)
		if source == "" {
			continue
		}
		source = filepath.Clean(source)
		if !filepath.IsAbs(source) || source == string(filepath.Separator) {
			return nil, errors.New("merge source roots must be non-root absolute paths")
		}
		if !filepath.IsAbs(destinationScope) || filepath.Clean(destinationScope) == string(filepath.Separator) {
			return nil, errors.New("merge destination scope must be a non-root absolute path")
		}
		changes = append(changes, PathChange{SourcePath: source, DestinationPath: filepath.Clean(destinationScope), DestinationScope: filepath.Clean(destinationScope)})
	}
	return changes, nil
}

func isTorrentHash(hash string) bool {
	if len(hash) != 40 {
		return false
	}
	for _, char := range hash {
		if !(char >= '0' && char <= '9') && !(char >= 'a' && char <= 'f') && !(char >= 'A' && char <= 'F') {
			return false
		}
	}
	return true
}

func selectedHashes(hashes []string) (string, error) {
	if len(hashes) == 0 {
		return "", errors.New("at least one hash is required")
	}
	seen := make(map[string]bool, len(hashes))
	for _, hash := range hashes {
		if !isTorrentHash(hash) {
			return "", fmt.Errorf("invalid hash")
		}
		hash = strings.ToLower(hash)
		if seen[hash] {
			return "", errors.New("duplicate hash")
		}
		seen[hash] = true
	}
	return strings.Join(hashes, ","), nil
}

func ReadApplyResults(path string) ([]ApplyResult, error) {
	rows, err := readTSV(path)
	if err != nil {
		return nil, err
	}
	results := make([]ApplyResult, 0, len(rows))
	for _, row := range rows {
		id := strings.TrimSpace(row["hash"])
		if id == "" {
			continue
		}
		results = append(results, ApplyResult{ID: id, Result: strings.TrimSpace(row["result"]), Detail: strings.TrimSpace(row["detail"])})
	}
	return results, nil
}

func readTSV(path string) ([]map[string]string, error) {
	payload, _, found, err := readSorterStatePayload(path)
	if err != nil {
		return nil, err
	}
	if found {
		var rows []map[string]string
		if err := json.Unmarshal(payload, &rows); err != nil {
			return nil, fmt.Errorf("decode compressed SQLite sorter state %s: %w", filepath.Base(path), err)
		}
		for index, row := range rows {
			if row == nil {
				return nil, fmt.Errorf("invalid compressed SQLite sorter row %d in %s", index, filepath.Base(path))
			}
		}
		return rows, nil
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	reader := csv.NewReader(file)
	reader.Comma = '\t'
	reader.FieldsPerRecord = -1
	header, err := reader.Read()
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]string, 0)
	for {
		record, err := reader.Read()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, err
		}
		row := make(map[string]string, len(header))
		for index, key := range header {
			if index < len(record) {
				row[key] = record[index]
			}
		}
		rows = append(rows, row)
	}
	return rows, nil
}

func sorterStateStamp(path string) (string, error) {
	_, updatedAt, found, err := readSorterStatePayload(path)
	if err != nil {
		return "", err
	}
	if found {
		return "sqlite:" + strconv.FormatInt(updatedAt, 10), nil
	}
	info, err := os.Stat(path)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	return "file:" + strconv.FormatInt(info.ModTime().UnixNano(), 10), nil
}

func readSorterStatePayload(path string) ([]byte, int64, bool, error) {
	databasePath := filepath.Join(filepath.Dir(path), "sorter-state.sqlite")
	if _, err := os.Stat(databasePath); errors.Is(err, os.ErrNotExist) {
		return nil, 0, false, nil
	} else if err != nil {
		return nil, 0, false, err
	}
	database, err := sql.Open("sqlite", databasePath)
	if err != nil {
		return nil, 0, false, err
	}
	defer database.Close()
	var codec string
	var compressed []byte
	var expectedSize int64
	var expectedDigest string
	var updatedAt int64
	err = database.QueryRow(`SELECT codec,payload,uncompressed_bytes,sha256,updated_at
		FROM sorter_state WHERE name=?`, filepath.Base(path)).Scan(
		&codec, &compressed, &expectedSize, &expectedDigest, &updatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, 0, false, nil
	}
	if err != nil {
		return nil, 0, false, err
	}
	if codec != "zlib" {
		return nil, 0, false, fmt.Errorf("unsupported SQLite sorter-state codec for %s: %q", filepath.Base(path), codec)
	}
	reader, err := zlib.NewReader(bytes.NewReader(compressed))
	if err != nil {
		return nil, 0, false, fmt.Errorf("decompress SQLite sorter state %s: %w", filepath.Base(path), err)
	}
	payload, readErr := io.ReadAll(reader)
	closeErr := reader.Close()
	if readErr != nil {
		return nil, 0, false, fmt.Errorf("read SQLite sorter state %s: %w", filepath.Base(path), readErr)
	}
	if closeErr != nil {
		return nil, 0, false, fmt.Errorf("close SQLite sorter state %s: %w", filepath.Base(path), closeErr)
	}
	digest := sha256.Sum256(payload)
	if int64(len(payload)) != expectedSize || hex.EncodeToString(digest[:]) != expectedDigest {
		return nil, 0, false, fmt.Errorf("SQLite sorter-state integrity mismatch: %s", filepath.Base(path))
	}
	return payload, updatedAt, true, nil
}

func firstNonEmpty(value, fallback string) string {
	if strings.TrimSpace(value) != "" {
		return strings.TrimSpace(value)
	}
	return fallback
}

func categoryFrom(destination string) string {
	for _, part := range strings.Split(filepath.Clean(destination), string(filepath.Separator)) {
		if strings.HasPrefix(part, "_") && len(part) > 1 {
			return part
		}
	}
	return ""
}

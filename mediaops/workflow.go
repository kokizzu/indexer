package mediaops

import (
	"bufio"
	"context"
	"encoding/csv"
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

func (w Workflow) ApplySelected(ctx context.Context, hashes []string, onLine func(string)) ([]ApplyResult, error) {
	selection, err := selectedHashes(hashes)
	if err != nil {
		return nil, fmt.Errorf("invalid qBittorrent hash selection for apply: %w", err)
	}
	resultsPath := filepath.Join(w.Dir, resultsRelative)
	before, statErr := os.Stat(resultsPath)
	runErr := w.runTargetWithEnv(ctx, "apply-sort-finished-qbt-current-selected", map[string]string{"QBT_SORT_HASHES": selection}, onLine)
	after, afterErr := os.Stat(resultsPath)
	if afterErr != nil {
		if runErr != nil {
			return nil, errors.Join(runErr, fmt.Errorf("read apply receipt: %w", afterErr))
		}
		return nil, fmt.Errorf("read apply receipt: %w", afterErr)
	}
	if statErr == nil && !after.ModTime().After(before.ModTime()) {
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

func (w Workflow) runTarget(ctx context.Context, target string, onLine func(string)) error {
	return w.runTargetWithEnv(ctx, target, nil, onLine)
}

func (w Workflow) runTargetWithEnv(ctx context.Context, target string, values map[string]string, onLine func(string)) error {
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
	var readers sync.WaitGroup
	read := func(pipe io.Reader) {
		defer readers.Done()
		scanner := bufio.NewScanner(pipe)
		scanner.Buffer(make([]byte, 4096), 1024*1024)
		for scanner.Scan() {
			if onLine != nil {
				callbacks.Lock()
				onLine(scanner.Text())
				callbacks.Unlock()
			}
		}
	}
	readers.Add(2)
	go read(stdout)
	go read(stderr)
	waitErr := cmd.Wait()
	readers.Wait()
	if waitErr != nil {
		return fmt.Errorf("sorter target %s: %w", target, waitErr)
	}
	return nil
}

func ReadPlan(path string) ([]PlanItem, error) {
	rows, err := readTSV(path)
	if err != nil {
		return nil, err
	}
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

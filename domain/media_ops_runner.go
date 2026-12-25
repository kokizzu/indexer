package domain

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"

	"indexer/mediaops"
)

var ErrMediaOpsRunActive = errors.New("a media sort run is already active")

var mediaEpisodeIDs = regexp.MustCompile(`(?i)S[0-9]{1,2}E[0-9]{1,3}`)

const (
	mediaOpsSortQueue      = "qbt-sort"
	mediaOpsSyncQueue      = "index-sync"
	mediaOpsIntegrityQueue = "integrity-check"
	mediaOpsSortTask       = "completed-qbt-sort"
	mediaOpsSyncTask       = "clickhouse-path-sync"
	mediaOpsIntegrityTask  = "full-video-decode"
)

func (d *Domain) StartMediaOpsSort() (mediaops.Snapshot, error) {
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	if err := workflow.Validate(); err != nil {
		return mediaops.Snapshot{}, err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	runID, err := newMediaOpsRunID("qbt-sort")
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if _, _, err := store.EnqueueRunUnique(mediaops.Run{
		ID: runID, Task: mediaOpsSortTask, QueueName: mediaOpsSortQueue, Priority: 10,
		Activity: "Waiting to refresh completed qBittorrent queue",
	}); err != nil {
		return mediaops.Snapshot{}, err
	}
	d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	return store.Snapshot()
}

func (d *Domain) StartMediaOpsIndexSync() (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	pending, err := store.PendingSyncCount()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if pending > 0 && d.Store != nil && strings.TrimSpace(d.Cfg.ClickHouseURL) != "" {
		if _, _, err := d.enqueueMediaOpsSync(store, pending); err != nil {
			return mediaops.Snapshot{}, err
		}
		d.startMediaOpsQueueWorker(mediaOpsSyncQueue)
	}
	return store.Snapshot()
}

func (d *Domain) StartMediaOpsIntegrityCheck() (mediaops.Snapshot, error) {
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	if err := workflow.Validate(); err != nil {
		return mediaops.Snapshot{}, err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if existing, _, err := store.ResumeInterruptedRun(mediaOpsIntegrityQueue, mediaOpsIntegrityTask); err != nil {
		return mediaops.Snapshot{}, err
	} else if existing.ID != "" {
		d.startMediaOpsQueueWorker(mediaOpsIntegrityQueue)
		return store.SnapshotForRun(existing.ID)
	}

	roots := d.Cfg.AllRoots()
	if len(roots) == 0 {
		return mediaops.Snapshot{}, errors.New("no configured media roots for integrity check")
	}
	if _, err := d.CheckMediaMounts(roots, false); err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount preflight: %w", err)
	}
	entries, err := d.MediaLibrarySnapshot(roots)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	items := make([]mediaops.PlanItem, 0, len(entries))
	for _, entry := range entries {
		path := filepath.Clean(strings.TrimSpace(entry.Path))
		if entry.IsDir != 0 || entry.Size <= 0 || !filepath.IsAbs(path) || !isConfiguredMediaOpsVideo(path, d.Cfg.MoviesExts) {
			continue
		}
		if _, ok := d.mediaIndexRootFor(path); !ok {
			continue
		}
		itemID := mediaIntegrityItemID(path, entry.Size, entry.ModifiedAt)
		items = append(items, mediaops.PlanItem{
			ID: itemID, Title: entry.Base, State: "pending", SourcePath: path,
			SizeBytes: entry.Size, FileModifiedAt: entry.ModifiedAt,
		})
	}
	if len(items) == 0 {
		snapshot, err := store.Snapshot()
		if err != nil {
			return mediaops.Snapshot{}, err
		}
		snapshot.Message = "No eligible videos in the current ClickHouse library snapshot"
		return snapshot, nil
	}
	runID, err := newMediaOpsRunID("integrity-check")
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	run, _, err := store.EnqueueRunWithItemsUnique(mediaops.Run{
		ID: runID, Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue, Priority: 5,
		Activity: fmt.Sprintf("Queued %d indexed videos for full decode", len(items)),
	}, items)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	d.startMediaOpsQueueWorker(mediaOpsIntegrityQueue)
	return store.SnapshotForRun(run.ID)
}

func (d *Domain) StartMediaOpsWorkers() error {
	if err := (mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}).Validate(); err != nil {
		return err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return err
	}
	recoveryID, err := newMediaOpsRunID("qbt-sort-recovery")
	if err != nil {
		return err
	}
	if _, _, err := store.RequeueInterruptedRun(mediaOpsSortQueue, mediaOpsSortTask, recoveryID); err != nil {
		return err
	}
	d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	if integrityRun, _, err := store.ResumeInterruptedRun(mediaOpsIntegrityQueue, mediaOpsIntegrityTask); err != nil {
		return err
	} else if integrityRun.ID != "" {
		d.startMediaOpsQueueWorker(mediaOpsIntegrityQueue)
	}
	pending, err := store.PendingSyncCount()
	if err != nil {
		return err
	}
	if pending > 0 {
		_, err = d.StartMediaOpsIndexSync()
	}
	return err
}

func newMediaOpsRunID(prefix string) (string, error) {
	var entropy [12]byte
	if _, err := rand.Read(entropy[:]); err != nil {
		return "", err
	}
	return prefix + "-" + hex.EncodeToString(entropy[:]), nil
}

func mediaIntegrityItemID(path string, size, modifiedAt int64) string {
	identity := fmt.Sprintf("%s\x00%d\x00%d", filepath.Clean(path), size, modifiedAt)
	digest := sha256.Sum256([]byte(identity))
	return hex.EncodeToString(digest[:])
}

func isConfiguredMediaOpsVideo(path string, extensions []string) bool {
	extension := strings.TrimPrefix(strings.ToLower(filepath.Ext(path)), ".")
	if extension == "" {
		return false
	}
	for _, configured := range extensions {
		configured = strings.TrimPrefix(strings.ToLower(strings.TrimSpace(configured)), ".")
		if configured != "" && extension == configured {
			return true
		}
	}
	return false
}

func (d *Domain) startMediaOpsQueueWorker(queueName string) {
	d.mediaOpsWorkerMu.Lock()
	if d.mediaOpsWorkers[queueName] {
		d.mediaOpsWorkerMu.Unlock()
		return
	}
	d.mediaOpsWorkers[queueName] = true
	d.mediaOpsWorkerMu.Unlock()
	go d.runMediaOpsQueue(context.Background(), queueName)
}

func (d *Domain) runMediaOpsQueue(ctx context.Context, queueName string) {
	store, err := d.mediaOpsStore()
	if err != nil {
		log.Printf("media-ops queue %s: open state: %v", queueName, err)
		d.stopMediaOpsQueueWorker(queueName)
		return
	}
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	retryCompletedSync := false
	for {
		run, claimed, err := store.ClaimNextRun(queueName)
		if err != nil {
			log.Printf("media-ops queue %s: claim: %v", queueName, err)
			d.stopMediaOpsQueueWorker(queueName)
			return
		}
		if !claimed {
			if queueName == mediaOpsSyncQueue && retryCompletedSync {
				pending, pendingErr := store.PendingSyncCount()
				if pendingErr != nil {
					log.Printf("media-ops queue %s: pending receipt count: %v", queueName, pendingErr)
					d.stopMediaOpsQueueWorker(queueName)
					return
				}
				if pending > 0 {
					if _, _, err := d.enqueueMediaOpsSync(store, pending); err != nil {
						log.Printf("media-ops queue %s: enqueue remaining receipts: %v", queueName, err)
						d.stopMediaOpsQueueWorker(queueName)
						return
					}
					retryCompletedSync = false
					continue
				}
			}
			d.mediaOpsWorkerMu.Lock()
			run, claimed, err = store.ClaimNextRun(queueName)
			if err != nil {
				d.mediaOpsWorkerMu.Unlock()
				log.Printf("media-ops queue %s: final claim: %v", queueName, err)
				d.stopMediaOpsQueueWorker(queueName)
				return
			}
			if !claimed {
				delete(d.mediaOpsWorkers, queueName)
				d.mediaOpsWorkerMu.Unlock()
				return
			}
			d.mediaOpsWorkerMu.Unlock()
		}

		switch {
		case queueName == mediaOpsSortQueue && run.Task == mediaOpsSortTask:
			d.runMediaOpsSort(ctx, workflow, store, run.ID)
		case queueName == mediaOpsSyncQueue && run.Task == mediaOpsSyncTask:
			retryCompletedSync = d.runMediaOpsIndexSync(store, run.ID) == "completed"
		case queueName == mediaOpsIntegrityQueue && run.Task == mediaOpsIntegrityTask:
			d.runMediaOpsIntegrity(ctx, workflow, store, run.ID)
		default:
			d.finishMediaOpsRun(store, run.ID, "failed", "dispatch", "No worker registered for task", fmt.Sprintf("queue=%s task=%s", queueName, run.Task))
		}
	}
}

func (d *Domain) stopMediaOpsQueueWorker(queueName string) {
	d.mediaOpsWorkerMu.Lock()
	delete(d.mediaOpsWorkers, queueName)
	d.mediaOpsWorkerMu.Unlock()
}

func (d *Domain) runMediaOpsIndexSync(store *mediaops.Store, runID string) string {
	_ = store.UpdateRun(runID, mediaops.Run{Status: "running", Phase: "index-sync", Activity: "Applying recorded path changes to ClickHouse"})
	for {
		if err := d.syncMediaOpsMoves(store); err != nil {
			d.finishMediaOpsRun(store, runID, "partial", "index-sync", "ClickHouse sync is pending retry", err.Error())
			return "partial"
		}
		pending, err := store.PendingSyncCount()
		if err != nil {
			d.finishMediaOpsRun(store, runID, "failed", "index-sync", "Could not count remaining index receipts", err.Error())
			return "failed"
		}
		if pending == 0 {
			d.finishMediaOpsRun(store, runID, "completed", "completed", "ClickHouse path index is up to date", "")
			return "completed"
		}
		_ = store.UpdateRun(runID, mediaops.Run{Status: "running", Phase: "index-sync", Activity: fmt.Sprintf("Applying %d remaining path changes", pending)})
	}
}

func (d *Domain) runMediaOpsIntegrity(ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string) {
	items, err := store.PendingItems(runID)
	if err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "full-decode", "Could not load durable integrity items", err.Error())
		return
	}
	if err := store.UpdateRun(runID, mediaops.Run{
		Status: "running", Phase: "full-decode", Activity: fmt.Sprintf("Full decode checks: %d pending", len(items)),
	}); err != nil {
		log.Printf("media-ops integrity run %s: start progress: %v", runID, err)
		if finishErr := store.UpdateRun(runID, mediaops.Run{
			Status: "failed", Phase: "full-decode", Activity: "Could not persist integrity-run start progress",
			LastError: err.Error(),
		}); finishErr != nil {
			log.Printf("media-ops integrity run %s: could not persist failed start state: %v", runID, finishErr)
		}
		return
	}
	var failures []string
	for index, item := range items {
		if err := store.UpdateItem(runID, item.ID, "running", "", ""); err != nil {
			failures = append(failures, fmt.Sprintf("%s: could not persist running state: %v", item.Title, err))
			continue
		}
		before, identityErr := d.checkIntegrityItemIdentity(item)
		if identityErr != nil {
			_ = store.UpdateItem(runID, item.ID, "held", identityErr.Error(), "")
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, identityErr.Error()))
			continue
		}

		_ = store.UpdateRun(runID, mediaops.Run{
			Status: "running", Phase: "full-decode", CurrentItem: item.Title,
			Activity: fmt.Sprintf("Checking video %d of %d", index+1, len(items)),
		})
		var progressErr error
		itemCtx, cancel := context.WithCancel(ctx)
		verifyErr := workflow.VerifyIntegrity(itemCtx, item.SourcePath, func(line string) {
			line = strings.TrimSpace(line)
			if len(line) > 600 {
				line = line[:600]
			}
			if line == "" || progressErr != nil {
				return
			}
			progressErr = store.UpdateRun(runID, mediaops.Run{
				Status: "running", Phase: "full-decode", CurrentItem: item.Title, Activity: line,
			})
			if progressErr != nil {
				cancel()
			}
		})
		cancel()
		if progressErr != nil {
			_ = store.UpdateItem(runID, item.ID, "failed", "Could not persist decode progress", progressErr.Error())
			failures = append(failures, fmt.Sprintf("%s: could not persist decode progress: %v", item.Title, progressErr))
			continue
		}
		if mountErr := d.checkIntegrityMount(item.SourcePath); mountErr != nil {
			_ = store.UpdateItem(runID, item.ID, "held", "mount changed or became unavailable during decode", mountErr.Error())
			failures = append(failures, fmt.Sprintf("%s: mount changed or became unavailable during decode: %v", item.Title, mountErr))
			continue
		}
		after, statErr := os.Lstat(item.SourcePath)
		if afterErr := validateIntegrityAfter(item, before, after, statErr); afterErr != nil {
			_ = store.UpdateItem(runID, item.ID, "held", afterErr.Error(), "")
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, afterErr.Error()))
			continue
		}
		if verifyErr != nil {
			message := verifyErr.Error()
			_ = store.UpdateItem(runID, item.ID, "failed", "Full decode failed", message)
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, message))
			continue
		}
		reason := "Full video decode passed"
		_ = store.UpdateItem(runID, item.ID, "verified", reason, "")
	}

	snapshot, snapshotErr := store.SnapshotForRun(runID)
	if snapshotErr != nil {
		d.finishMediaOpsRun(store, runID, "failed", "completed", "Could not summarize integrity run", snapshotErr.Error())
		return
	}
	status := "completed"
	if snapshot.Run.Pending > 0 || snapshot.Run.Running > 0 || snapshot.Run.Held > 0 || snapshot.Run.Failed > 0 || len(failures) > 0 {
		status = "partial"
	}
	d.finishMediaOpsRun(store, runID, status, "completed", fmt.Sprintf(
		"Full decode finished: %d verified, %d held, %d failed", snapshot.Run.Verified, snapshot.Run.Held, snapshot.Run.Failed,
	), strings.Join(uniqueStrings(failures), "; "))
}

func (d *Domain) checkIntegrityItemIdentity(item mediaops.PlanItem) (os.FileInfo, error) {
	path := filepath.Clean(strings.TrimSpace(item.SourcePath))
	if !filepath.IsAbs(path) || path == string(filepath.Separator) {
		return nil, errors.New("indexed video path is not a non-root absolute path")
	}
	if _, ok := d.mediaIndexRootFor(path); !ok {
		return nil, errors.New("indexed video path is outside configured media roots")
	}
	if err := d.checkIntegrityMount(path); err != nil {
		return nil, fmt.Errorf("media mount preflight: %w", err)
	}
	info, err := os.Lstat(path)
	if err != nil {
		return nil, fmt.Errorf("indexed video is unavailable; held without inferring deletion: %w", err)
	}
	if !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 {
		return nil, errors.New("indexed video is not a regular non-symlink file")
	}
	if !isIndexedIdentity(info, item) {
		return nil, errors.New("indexed video size or modification time changed; refresh inventory before retrying")
	}
	return info, nil
}

func (d *Domain) checkIntegrityMount(path string) error {
	_, err := d.CheckMediaMounts([]string{path}, false)
	return err
}

func isIndexedIdentity(info os.FileInfo, item mediaops.PlanItem) bool {
	if info == nil || !info.Mode().IsRegular() || info.Size() != item.SizeBytes {
		return false
	}
	return item.FileModifiedAt <= 0 || info.ModTime().UnixMilli() == item.FileModifiedAt
}

func validateIntegrityAfter(item mediaops.PlanItem, before, after os.FileInfo, statErr error) error {
	if statErr != nil {
		return fmt.Errorf("video disappeared after decode; held without changing inventory: %w", statErr)
	}
	if before == nil || after == nil || !isIndexedIdentity(after, item) || !os.SameFile(before, after) || before.ModTime() != after.ModTime() {
		return errors.New("video identity changed during decode; result not recorded as verified")
	}
	return nil
}

func (d *Domain) enqueueMediaOpsSync(store *mediaops.Store, pending int) (mediaops.Run, bool, error) {
	runID, err := newMediaOpsRunID("index-sync")
	if err != nil {
		return mediaops.Run{}, false, err
	}
	return store.EnqueueRunUnique(mediaops.Run{
		ID: runID, Task: mediaOpsSyncTask, QueueName: mediaOpsSyncQueue, Priority: 10,
		Activity: fmt.Sprintf("Waiting to index %d recorded path changes", pending),
	})
}

func (d *Domain) runMediaOpsSort(ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string) {
	var activityMu sync.Mutex
	current := ""
	currentPhase := ""
	activity := func(phase string, items []mediaops.PlanItem, line string) {
		line = strings.TrimSpace(line)
		if line == "" {
			return
		}
		if len(line) > 600 {
			line = line[:600]
		}
		activityMu.Lock()
		defer activityMu.Unlock()
		if phase == "planning" && currentPhase != "planning" {
			return
		}
		if phase != "planning" {
			currentPhase = phase
		}
		if len(items) == 1 && (phase == "applying" || phase == "verifying") {
			current = items[0].Title
		}
		for _, item := range items {
			if item.SourcePath != "" && strings.Contains(line, item.SourcePath) {
				current = item.Title
				_ = store.UpdateItem(runID, item.ID, "running", "", "")
				break
			}
			if strings.HasPrefix(line, "verify ") && strings.HasSuffix(line, item.Title) {
				current = item.Title
			}
		}
		_ = store.UpdateRunActivity(runID, mediaops.Run{
			Status: "running", Phase: phase, CurrentItem: current,
			Activity: line,
		})
	}

	attempted := map[string]mediaops.PlanItem{}
	attempts := map[string]int{}
	var runErrors []string
	for pass := 1; ; pass++ {
		passActions := 0
		passRetries := 0
		_ = store.UpdateRun(runID, mediaops.Run{
			Status: "running", Phase: "planning",
			Activity: fmt.Sprintf("Planning completed qBittorrent titles (pass %d)", pass),
		})
		activityMu.Lock()
		currentPhase, current = "planning", ""
		activityMu.Unlock()
		planErr := workflow.PlanGroupsBuffered(ctx, func(line string) { activity("planning", nil, line) }, func(group []mediaops.PlanItem) error {
			guardPlanItems(group)
			sort.SliceStable(group, func(left, right int) bool {
				if group[left].State != group[right].State {
					return group[left].State == "pending"
				}
				if group[left].SizeBytes != group[right].SizeBytes {
					return group[left].SizeBytes < group[right].SizeBytes
				}
				return group[left].ID < group[right].ID
			})
			if err := store.UpsertPlan(mediaops.Run{
				ID: runID, Task: "completed-qbt-sort", Status: "running", Phase: "pipeline",
				Activity: fmt.Sprintf("Queued %d items from title group %q", len(group), firstPlanTitle(group)),
			}, group); err != nil {
				return fmt.Errorf("persist streamed title group: %w", err)
			}
			for _, item := range group {
				if prior, ok := attempted[item.ID]; ok {
					_ = store.UpdateItem(runID, item.ID, prior.State, prior.Reason, prior.Error)
					continue
				}
				if item.State != "pending" {
					continue
				}
				activity("applying", []mediaops.PlanItem{item}, "Starting selected qBittorrent action")
				processed, changed, retryable, itemErr := d.applyMediaOpsSortItem(ctx, workflow, store, runID, item, activity)
				attempts[item.ID]++
				if changed {
					passActions++
				}
				if retryable && attempts[item.ID] < 2 {
					passRetries++
					continue
				}
				attempted[item.ID] = processed
				if itemErr != "" {
					runErrors = append(runErrors, itemErr)
				}
			}
			return nil
		})
		if planErr != nil {
			runErrors = append(runErrors, planErr.Error())
			break
		}
		if passActions == 0 && passRetries == 0 {
			break
		}
	}

	lastError := strings.Join(uniqueStrings(runErrors), "; ")
	snapshot, snapshotErr := store.Snapshot()
	if snapshotErr != nil {
		d.finishMediaOpsRun(store, runID, "failed", "completed", "Could not summarize sorter run", snapshotErr.Error())
		return
	}
	status := "completed"
	if snapshot.Run.Pending > 0 || snapshot.Run.Running > 0 || snapshot.Run.Held > 0 || snapshot.Run.Failed > 0 || lastError != "" {
		status = "partial"
	}
	d.finishMediaOpsRun(store, runID, status, "completed", fmt.Sprintf("Sort pass finished: %d moved, %d deleted, %d held, %d failed", snapshot.Run.Moved, snapshot.Run.Deleted, snapshot.Run.Held, snapshot.Run.Failed), lastError)
	_, _ = d.StartMediaOpsIndexSync()
}

func (d *Domain) applyMediaOpsSortItem(
	ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string,
	item mediaops.PlanItem, activity func(string, []mediaops.PlanItem, string),
) (mediaops.PlanItem, bool, bool, string) {
	if err := store.UpdateRun(runID, mediaops.Run{
		Status: "running", Phase: "applying", CurrentItem: item.Title,
		Activity: fmt.Sprintf("Applying completed qBittorrent item %q", item.Title),
	}); err != nil {
		item.State, item.Error = "failed", err.Error()
		_ = store.UpdateItem(runID, item.ID, item.State, "", err.Error())
		return item, false, false, err.Error()
	}
	if err := store.UpdateItem(runID, item.ID, "running", "", ""); err != nil {
		item.State, item.Error = "failed", err.Error()
		return item, false, false, err.Error()
	}

	results, applyErr := workflow.ApplySelected(ctx, []string{item.ID}, func(line string) {
		activity("applying", []mediaops.PlanItem{item}, line)
	})
	result, found := selectedResult(results, item.ID)
	if !found {
		message := "No apply receipt was written for this selected hash"
		if applyErr != nil {
			message = applyErr.Error()
		}
		item.State, item.Error = "failed", message
		_ = store.UpdateItem(runID, item.ID, item.State, "", message)
		return item, false, false, message
	}

	state, reason := applyResultState(result), result.Detail
	var receiptErr error
	switch state {
	case "moved":
		receiptErr = store.RecordMoveScoped(runID, item.ID, item.SourcePath, item.DestinationPath, item.DestinationScope)
	case "deleted":
		if result.Result == "deleted_qbt_duplicate_and_merged" {
			receiptErr = store.RecordDeleteAndPathChanges(runID, item.ID, item.SourcePath, item.PathChanges)
		} else {
			receiptErr = store.RecordDelete(runID, item.ID, item.SourcePath)
		}
	default:
		receiptErr = store.UpdateItem(runID, item.ID, state, reason, "")
	}
	if receiptErr != nil {
		state, reason = "failed", "Could not persist operation receipt"
		_ = store.UpdateItem(runID, item.ID, state, reason, receiptErr.Error())
	} else if (state == "moved" || state == "deleted") && reason != "" {
		_ = store.UpdateItem(runID, item.ID, state, reason, "")
	}
	item.State, item.Reason = state, reason
	changed := state == "moved" || state == "deleted"
	var errorsFound []string
	if receiptErr != nil {
		errorsFound = append(errorsFound, receiptErr.Error())
	}
	if applyErr != nil {
		errorsFound = append(errorsFound, applyErr.Error())
	}
	if result.Result == "error" && !sorterGuardHold(reason) {
		errorsFound = append(errorsFound, reason)
	}
	if changed {
		if _, syncErr := d.StartMediaOpsIndexSync(); syncErr != nil {
			errorsFound = append(errorsFound, "could not queue ClickHouse path sync: "+syncErr.Error())
		}
		var verifyFailure bool
		verifyErr := workflow.VerifySelected(ctx, []string{item.ID}, func(line string) {
			activity("verifying", []mediaops.PlanItem{item}, line)
			if strings.HasPrefix(line, "verify FAIL ") {
				verifyFailure = true
			}
		})
		if verifyErr != nil || verifyFailure {
			if verifyErr == nil {
				verifyErr = errors.New("selected post-apply verification failed")
			}
			item.State, item.Error, item.Reason = "failed", "Selected post-apply verification failed", verifyErr.Error()
			_ = store.UpdateItem(runID, item.ID, item.State, item.Reason, item.Error)
			errorsFound = append(errorsFound, verifyErr.Error())
		}
	}
	if state == "failed" && mediaOpsStalePlanFailure(reason) {
		return item, changed, true, strings.Join(uniqueStrings(errorsFound), "; ")
	}
	return item, changed, false, strings.Join(uniqueStrings(errorsFound), "; ")
}

func mediaOpsStalePlanFailure(reason string) bool {
	for _, hint := range []string{
		"source changed since plan", "source size changed since plan",
		"destination is occupied", "planned merge source is qB-managed at apply time",
		"source content is missing or unresolved at apply time", "torrent is no longer complete",
		"qB batch member layout changed since the plan",
	} {
		if strings.Contains(strings.ToLower(reason), strings.ToLower(hint)) {
			return true
		}
	}
	return false
}

func firstPlanTitle(items []mediaops.PlanItem) string {
	for _, item := range items {
		if strings.TrimSpace(item.Title) != "" {
			return item.Title
		}
	}
	return "unknown title"
}

func nextPendingMediaOpsBatch(items []mediaops.PlanItem) []mediaops.PlanItem {
	for _, item := range items {
		if item.State == "pending" {
			return []mediaops.PlanItem{item}
		}
	}
	return nil
}

func guardPlanItems(items []mediaops.PlanItem) {
	for index := range items {
		item := &items[index]
		if item.State != "pending" {
			continue
		}
		if reason := conflictingCleanupEpisodeIdentity(*item); reason != "" {
			item.State = "held"
			item.Reason = strings.TrimSpace(item.Reason + "; " + reason)
		}
	}
}

func conflictingCleanupEpisodeIdentity(item mediaops.PlanItem) string {
	if item.MergeCount > 0 {
		return ""
	}
	sourceIDs := episodeIDSet(filepath.Base(item.SourcePath))
	if len(sourceIDs) == 0 {
		return ""
	}
	for _, cleanupPath := range item.CleanupPaths {
		cleanupIDs := episodeIDSet(filepath.Base(cleanupPath))
		if len(cleanupIDs) == 0 || sameEpisodeIDs(sourceIDs, cleanupIDs) {
			continue
		}
		return fmt.Sprintf("safety hold: cleanup candidate episode identity %s conflicts with source %s", joinEpisodeIDs(cleanupIDs), joinEpisodeIDs(sourceIDs))
	}
	return ""
}

func episodeIDSet(value string) map[string]bool {
	ids := map[string]bool{}
	for _, id := range mediaEpisodeIDs.FindAllString(value, -1) {
		ids[strings.ToUpper(id)] = true
	}
	return ids
}

func sameEpisodeIDs(left, right map[string]bool) bool {
	if len(left) != len(right) {
		return false
	}
	for id := range left {
		if !right[id] {
			return false
		}
	}
	return true
}

func joinEpisodeIDs(ids map[string]bool) string {
	values := make([]string, 0, len(ids))
	for id := range ids {
		values = append(values, id)
	}
	sort.Strings(values)
	return strings.Join(values, ",")
}

func selectedResult(results []mediaops.ApplyResult, hash string) (mediaops.ApplyResult, bool) {
	for _, result := range results {
		if result.ID == hash {
			return result, true
		}
	}
	return mediaops.ApplyResult{}, false
}

func applyResultState(result mediaops.ApplyResult) string {
	switch result.Result {
	case "moved_and_qbt_removed", "merged_qbt_collision", "merged_qbt_batch_and_qbt_removed":
		return "moved"
	case "deleted_qbt_and_file", "deleted_qbt_batch_duplicate", "deleted_qbt_duplicate_and_merged":
		return "deleted"
	case "already_absent":
		return "held"
	case "error":
		if sorterGuardHold(result.Detail) {
			return "held"
		}
	}
	return "failed"
}

func uniqueStrings(values []string) []string {
	seen := map[string]bool{}
	unique := make([]string, 0, len(values))
	for _, value := range values {
		value = strings.TrimSpace(value)
		if value != "" && !seen[value] {
			seen[value] = true
			unique = append(unique, value)
		}
	}
	return unique
}

func sorterGuardHold(detail string) bool {
	lower := strings.ToLower(detail)
	for _, phrase := range []string{
		"no longer complete", "source content is missing", "source changed since plan", "source size changed",
		"destination filename exists", "keeper is missing or changed", "collision", "duplicate retained",
	} {
		if strings.Contains(lower, phrase) {
			return true
		}
	}
	return false
}

func (d *Domain) finishMediaOpsRun(store *mediaops.Store, runID, status, phase, activity, lastError string) {
	_ = store.UpdateRun(runID, mediaops.Run{Status: status, Phase: phase, Activity: activity, LastError: lastError})
}
